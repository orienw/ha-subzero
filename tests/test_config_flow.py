"""Account setup, appliance selection and reauthentication through HA."""

import asyncio
import logging
from contextlib import suppress
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiohttp
import jwt
import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.data_entry_flow import FlowResultType, InvalidData, UnknownFlow

from custom_components.subzero.api import (
    API_BASE,
    ApiError,
    Appliance,
    RateLimited,
    token_state,
)
from custom_components.subzero.auth import (
    TOKEN_URL,
    InvalidAuth,
    InvalidCaptcha,
    InvalidVerificationCode,
    LoginChallenge,
    LoginError,
    LoginRateLimited,
    MfaCallTimeout,
)
from custom_components.subzero.const import DOMAIN
from tests.common import MockConfigEntry

from .conftest import make_tokens

pytestmark = pytest.mark.usefixtures("enable_custom_integrations")
CREDENTIALS = {"username": "owner@example.test", "password": "test-only-password"}
CAPTCHA_IMAGE = "data:image/png;base64,iVBORw0KGgo="
DEVICES = {
    "test-fridge": {"name": "Kitchen", "temperature_unit": "F"},
    "test-oven": {"name": "Wall oven", "temperature_unit": "C"},
}
APPLIANCES = [
    Appliance("test-fridge", "Kitchen", "F"),
    Appliance("test-oven", "Wall oven", "C"),
]


def _phonefactor_login(*, captcha_required: bool = True):
    async def _login(self, username, password):
        self.settings = {"api": "Phonefactor"}
        self.phone_numbers = [{"Id": 1, "MaskedNumber": "XXX-XXX-4550"}]
        self.captcha_required = captcha_required
        self.captcha_solved = not captcha_required
        raise LoginChallenge("MFA required")

    return _login


@pytest.fixture
def phone_sign_in():
    """Sign-ins that need a phone verification, and the mock that requests it."""
    with (
        patch(
            "custom_components.subzero.config_flow.SubZeroLogin.login",
            autospec=True,
            side_effect=_phonefactor_login(captcha_required=False),
        ),
        patch(
            "custom_components.subzero.config_flow.SubZeroLogin.request_mfa_verification",
            return_value=None,
        ) as request_mfa,
    ):
        yield request_mfa


def _captcha_loader(*images: str):
    iterator = iter(images)

    async def _get_captcha(self):
        self.captcha_image = next(iterator, CAPTCHA_IMAGE)
        return self.captcha_image

    return _get_captcha


@pytest.mark.parametrize("selected", [["test-fridge"], ["test-fridge", "test-oven"]])
async def test_setup_creates_entry_with_selected_appliances(hass, tokens, selected):
    with (
        patch("custom_components.subzero.config_flow.SubZeroLogin.login", return_value=tokens),
        patch("custom_components.subzero.api.SubZeroClient.appliances", return_value=APPLIANCES),
        patch("custom_components.subzero.async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": "user"})
        result = await hass.config_entries.flow.async_configure(result["flow_id"], CREDENTIALS)
        assert result["step_id"] == "device"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"device_ids": selected}
        )
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == CREDENTIALS["username"]
    assert result["data"] == {
        "devices": {key: DEVICES[key] for key in selected},
        "tokens": token_state(tokens),
        "username": CREDENTIALS["username"],
    }
    assert "password" not in result["data"]
    assert result["result"].unique_id == "test-owner"
    assert result["result"].version == 2
    assert result["result"].minor_version == 3


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (InvalidAuth("Rejected"), "invalid_auth"),
        (LoginChallenge("Verification needed"), "verification_required"),
        (LoginError("Unavailable"), "cannot_connect"),
        (ApiError("Unavailable"), "cannot_connect"),
        (RateLimited(300), "rate_limited"),
    ],
)
async def test_login_failure_keeps_the_form(hass, error, message):
    with patch("custom_components.subzero.config_flow.SubZeroLogin.login", side_effect=error):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}, data=CREDENTIALS
        )
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": message}


@pytest.mark.parametrize(
    ("stage", "request_name", "steps"),
    [
        ("sign_in", "login", []),
        ("verification_request", "request_mfa_verification", [{"method": "onewaysms"}]),
        ("verification_code", "verify_mfa_code", [{"method": "onewaysms"}, {"code": "123456"}]),
        ("verification_call", "poll_mfa_call", [{"method": "dialphone"}, None]),
    ],
)
async def test_sign_in_failure_logs_omit_request_details(
    hass, phone_sign_in, caplog, stage, request_name, steps
):
    caplog.set_level(logging.DEBUG, logger="custom_components.subzero")
    request = SimpleNamespace(real_url="https://example.test/confirmed?csrf_token=private-value")
    error = aiohttp.ClientResponseError(request, (), status=502)
    assert "private-value" in str(error)
    with patch(
        f"custom_components.subzero.config_flow.SubZeroLogin.{request_name}", side_effect=error
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}, data=CREDENTIALS
        )
        for step in steps:
            result = await hass.config_entries.flow.async_configure(result["flow_id"], step)
            await hass.async_block_till_done()
    assert result["errors"] == {"base": "cannot_connect"}
    assert (
        f"stage={stage} exception=ClientResponseError cause=None status=502 reason=None"
        in caplog.text
    )
    assert "private-value" not in caplog.text


@pytest.mark.parametrize("options", [False, True])
@pytest.mark.parametrize(
    ("response", "logged"),
    [
        ({"status": 503}, "cause=None status=503 reason=Sub-Zero returned HTTP 503."),
        (
            {"exc": aiohttp.ClientConnectionError("private-value")},
            "cause=ClientConnectionError status=None reason=Could not connect to Sub-Zero.",
        ),
    ],
)
async def test_appliance_list_failures_are_logged(
    hass, tokens, aioclient_mock, caplog, options, response, logged
):
    caplog.set_level(logging.DEBUG, logger="custom_components.subzero")
    aioclient_mock.get(API_BASE + "/consumerapp/user/devices", **response)
    if options:
        entry = MockConfigEntry(
            domain=DOMAIN, version=2, data={"tokens": token_state(tokens), "devices": DEVICES}
        )
        entry.add_to_hass(hass)
        result = await hass.config_entries.options.async_init(entry.entry_id)
    else:
        with patch("custom_components.subzero.config_flow.SubZeroLogin.login", return_value=tokens):
            result = await hass.config_entries.flow.async_init(
                DOMAIN, context={"source": "user"}, data=CREDENTIALS
            )
    assert result["errors"] == {"base": "cannot_connect"}
    stage = "configure_appliance_list" if options else "appliance_list"
    [record] = [r for r in caplog.records if r.name == "custom_components.subzero.config_flow"]
    assert record.levelno == logging.DEBUG
    assert record.exc_info is None
    assert f"stage={stage} exception=ApiError {logged}" in record.getMessage()
    assert "private-value" not in caplog.text


async def test_mfa_sms_login_and_wrong_code(hass, tokens):
    with (
        patch(
            "custom_components.subzero.config_flow.SubZeroLogin.login",
            autospec=True,
            side_effect=_phonefactor_login(),
        ),
        patch(
            "custom_components.subzero.config_flow.SubZeroLogin.get_captcha_challenge",
            autospec=True,
            side_effect=_captcha_loader(),
        ),
        patch(
            "custom_components.subzero.config_flow.SubZeroLogin.request_mfa_verification",
            return_value=None,
        ) as request_mfa,
        patch(
            "custom_components.subzero.config_flow.SubZeroLogin.verify_mfa_code",
            side_effect=[
                InvalidVerificationCode("Wrong code"),
                MfaCallTimeout("Expired"),
                tokens,
            ],
        ),
        patch("custom_components.subzero.api.SubZeroClient.appliances", return_value=APPLIANCES),
        patch("custom_components.subzero.async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}, data=CREDENTIALS
        )
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "mfa_challenge"
        assert [field.schema for field in result["data_schema"].schema] == ["captcha", "method"]
        assert result["description_placeholders"] == {
            "masked_phone": "XXX-XXX-4550",
            "captcha_image": f"\n\n![CAPTCHA]({CAPTCHA_IMAGE})",
        }

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"captcha": "ABCD", "method": "onewaysms"}
        )
        request_mfa.assert_awaited_once_with(auth_type="onewaysms", captcha_code="ABCD")
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "mfa_code"
        assert result["description_placeholders"] == {"masked_phone": "XXX-XXX-4550"}

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"code": "000000"}
        )
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "mfa_code"
        assert result["errors"] == {"base": "invalid_mfa_code"}

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"code": "000000"}
        )
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "mfa_challenge"
        assert result["errors"] == {"base": "mfa_code_expired"}
        assert [field.schema for field in result["data_schema"].schema] == ["captcha", "method"]
        assert result["description_placeholders"]["captcha_image"] == (
            f"\n\n![CAPTCHA]({CAPTCHA_IMAGE})"
        )

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"captcha": "ABCD", "method": "onewaysms"}
        )
        assert result["step_id"] == "mfa_code"

        result = await hass.config_entries.flow.async_configure(result["flow_id"], {"code": ""})
        assert result["step_id"] == "mfa_challenge"
        assert result["errors"] == {}
        assert [field.schema for field in result["data_schema"].schema] == ["captcha", "method"]

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"captcha": "ABCD", "method": "onewaysms"}
        )
        assert result["step_id"] == "mfa_code"

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"code": "123456"}
        )
        assert result["step_id"] == "device"
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"device_ids": ["test-fridge"]}
        )
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY


async def test_mfa_wrong_captcha_and_solved_captcha_hides_image(hass):
    new_captcha = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUg=="

    async def request_mfa(self, auth_type="onewaysms", captcha_code="", phone_id=None):
        if captcha_code == "WRONG":
            raise InvalidCaptcha("Wrong answer")
        self.captcha_solved = True
        raise LoginRateLimited("Too many requests")

    with (
        patch(
            "custom_components.subzero.config_flow.SubZeroLogin.login",
            autospec=True,
            side_effect=_phonefactor_login(),
        ),
        patch(
            "custom_components.subzero.config_flow.SubZeroLogin.get_captcha_challenge",
            autospec=True,
            side_effect=_captcha_loader(CAPTCHA_IMAGE, new_captcha),
        ),
        patch(
            "custom_components.subzero.config_flow.SubZeroLogin.request_mfa_verification",
            autospec=True,
            side_effect=request_mfa,
        ),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}, data=CREDENTIALS
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"captcha": "WRONG", "method": "onewaysms"}
        )
        assert result["step_id"] == "mfa_challenge"
        assert result["errors"] == {"base": "invalid_captcha"}
        assert [field.schema for field in result["data_schema"].schema] == ["captcha", "method"]
        assert result["description_placeholders"]["captcha_image"] == (
            f"\n\n![CAPTCHA]({new_captcha})"
        )

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"captcha": "ABCD", "method": "onewaysms"}
        )
        assert result["step_id"] == "mfa_challenge"
        assert result["errors"] == {"base": "rate_limited"}
        assert [field.schema for field in result["data_schema"].schema] == ["method"]
        assert result["description_placeholders"]["captcha_image"] == ""


async def test_mfa_phone_call_progress_and_timeout(hass, tokens, phone_sign_in):
    with (
        patch(
            "custom_components.subzero.config_flow.SubZeroLogin.poll_mfa_call",
            side_effect=[MfaCallTimeout("Timed out"), tokens],
        ),
        patch("custom_components.subzero.api.SubZeroClient.appliances", return_value=APPLIANCES),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}, data=CREDENTIALS
        )
        assert result["step_id"] == "mfa_challenge"
        assert [field.schema for field in result["data_schema"].schema] == ["method"]
        assert result["description_placeholders"]["captcha_image"] == ""

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"method": "dialphone"}
        )
        assert result["type"] is FlowResultType.SHOW_PROGRESS
        assert result["step_id"] == "mfa_call"
        assert result["progress_action"] == "wait_for_call"
        await hass.async_block_till_done()

        result = await hass.config_entries.flow.async_configure(result["flow_id"])
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "mfa_challenge"
        assert result["errors"] == {"base": "mfa_call_failed"}

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"method": "dialphone"}
        )
        assert result["type"] is FlowResultType.SHOW_PROGRESS
        await hass.async_block_till_done()

        result = await hass.config_entries.flow.async_configure(result["flow_id"])
        assert result["type"] is FlowResultType.FORM
        assert result["step_id"] == "device"


async def test_mfa_call_finish_reached_twice_shares_one_sign_in(hass, tokens, phone_sign_in):
    looking_up = asyncio.Event()
    release = asyncio.Event()

    async def slow_appliances(self):
        looking_up.set()
        await release.wait()
        return APPLIANCES

    with (
        patch(
            "custom_components.subzero.config_flow.SubZeroLogin.poll_mfa_call",
            return_value=tokens,
        ),
        patch(
            "custom_components.subzero.api.SubZeroClient.appliances",
            autospec=True,
            side_effect=slow_appliances,
        ) as appliances,
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}, data=CREDENTIALS
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"method": "dialphone"}
        )
        await hass.async_block_till_done()

        # The frontend and the call task's callback can both advance the flow to mfa_finish.
        first = asyncio.ensure_future(hass.config_entries.flow.async_configure(result["flow_id"]))
        second = asyncio.ensure_future(hass.config_entries.flow.async_configure(result["flow_id"]))
        await asyncio.wait_for(looking_up.wait(), 5)
        assert not first.done() and not second.done()
        release.set()
        results = await asyncio.gather(first, second)
    assert [result["step_id"] for result in results] == ["device", "device"]
    appliances.assert_awaited_once()


async def test_overlapping_call_requests_each_start_a_poll(hass, phone_sign_in):
    first_request = asyncio.Event()
    release = asyncio.Event()
    second_poll = asyncio.Event()

    async def request_mfa(auth_type="onewaysms", captcha_code="", phone_id=None):
        if phone_sign_in.await_count == 1:
            first_request.set()
            await release.wait()
        elif phone_sign_in.await_count > 3:
            raise LoginRateLimited("Too many requests")

    async def poll_call(self):
        if poll.await_count == 1:
            # Resumes the waiting request before Home Assistant's callback for this poll.
            release.set()
            raise MfaCallTimeout("Timed out")
        second_poll.set()
        await asyncio.Event().wait()

    phone_sign_in.side_effect = request_mfa
    with patch(
        "custom_components.subzero.config_flow.SubZeroLogin.poll_mfa_call",
        autospec=True,
        side_effect=poll_call,
    ) as poll:
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}, data=CREDENTIALS
        )
        flow_id = result["flow_id"]
        waiting = asyncio.ensure_future(
            hass.config_entries.flow.async_configure(flow_id, {"method": "dialphone"})
        )
        await asyncio.wait_for(first_request.wait(), 5)
        result = await hass.config_entries.flow.async_configure(flow_id, {"method": "dialphone"})
        assert result["type"] is FlowResultType.SHOW_PROGRESS
        async with asyncio.timeout(5):
            result = await waiting
        assert result["type"] is FlowResultType.SHOW_PROGRESS
        assert phone_sign_in.await_count == 2
        await asyncio.wait_for(second_poll.wait(), 5)
        assert poll.await_count == 2

        hass.config_entries.flow.async_abort(flow_id)
        await hass.async_block_till_done()


async def test_mfa_call_that_fails_at_once_requests_one_call(hass, phone_sign_in):
    async def failing_poll(self):
        raise LoginError("Invalid poll settings")

    phone_sign_in.side_effect = [None, None, LoginRateLimited("Too many requests")]
    with patch(
        "custom_components.subzero.config_flow.SubZeroLogin.poll_mfa_call",
        autospec=True,
        side_effect=failing_poll,
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}, data=CREDENTIALS
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"method": "dialphone"}
        )
        assert result["type"] is FlowResultType.SHOW_PROGRESS
        await hass.async_block_till_done()

        result = await hass.config_entries.flow.async_configure(result["flow_id"])
    assert phone_sign_in.await_count == 1
    assert result["step_id"] == "mfa_challenge"
    assert result["errors"] == {"base": "cannot_connect"}


@pytest.mark.parametrize(
    ("code_side_effect", "appliances_side_effect", "expected_error"),
    [
        (InvalidAuth("Expired"), APPLIANCES, "invalid_auth"),
        (LoginChallenge("Another step"), APPLIANCES, "verification_required"),
        (None, InvalidAuth("Rejected token"), "invalid_auth"),
        (None, ApiError("Unavailable"), "cannot_connect"),
        (None, RateLimited(300), "rate_limited"),
    ],
)
async def test_mfa_errors_after_verification_return_to_user_form(
    hass, tokens, phone_sign_in, code_side_effect, appliances_side_effect, expected_error
):
    with (
        patch(
            "custom_components.subzero.config_flow.SubZeroLogin.verify_mfa_code",
            side_effect=code_side_effect or [tokens],
        ),
        patch(
            "custom_components.subzero.api.SubZeroClient.appliances",
            side_effect=(
                appliances_side_effect
                if isinstance(appliances_side_effect, Exception)
                else [appliances_side_effect]
            ),
        ),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}, data=CREDENTIALS
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"method": "onewaysms"}
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"code": "123456"}
        )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": expected_error}
    fields = {field.schema: field for field in result["data_schema"].schema}
    assert fields["username"].description["suggested_value"] == CREDENTIALS["username"]


async def test_mfa_call_followed_by_another_step_returns_to_user_form(hass, phone_sign_in):
    with patch(
        "custom_components.subzero.config_flow.SubZeroLogin.poll_mfa_call",
        side_effect=LoginChallenge("Another step"),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}, data=CREDENTIALS
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"method": "dialphone"}
        )
        await hass.async_block_till_done()

        result = await hass.config_entries.flow.async_configure(result["flow_id"])
    assert result["step_id"] == "user"
    assert result["errors"] == {"base": "verification_required"}


async def test_closing_mfa_dialog_detaches_session_and_cancels_call_poll(hass, phone_sign_in):
    poll_started = asyncio.Event()
    poll_cancelled = False

    async def slow_poll(self):
        nonlocal poll_cancelled
        poll_started.set()
        try:
            await asyncio.Event().wait()
        except asyncio.CancelledError:
            poll_cancelled = True
            raise

    with (
        patch(
            "custom_components.subzero.config_flow.SubZeroLogin.poll_mfa_call",
            autospec=True,
            side_effect=slow_poll,
        ),
        patch.object(
            aiohttp.ClientSession, "detach", autospec=True, wraps=aiohttp.ClientSession.detach
        ) as detach,
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}, data=CREDENTIALS
        )
        assert result["step_id"] == "mfa_challenge"
        assert detach.call_count == 0

        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"method": "dialphone"}
        )
        assert result["type"] is FlowResultType.SHOW_PROGRESS
        await poll_started.wait()

        hass.config_entries.flow.async_abort(result["flow_id"])
        await hass.async_block_till_done()

    assert detach.call_count == 1
    assert poll_cancelled


async def test_closing_dialog_during_sign_in_detaches_the_session(hass):
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_login(self, username, password):
        started.set()
        await release.wait()
        await _phonefactor_login(captcha_required=False)(self, username, password)

    with (
        patch(
            "custom_components.subzero.config_flow.SubZeroLogin.login",
            autospec=True,
            side_effect=slow_login,
        ),
        patch.object(
            aiohttp.ClientSession, "detach", autospec=True, wraps=aiohttp.ClientSession.detach
        ) as detach,
    ):
        init = asyncio.ensure_future(
            hass.config_entries.flow.async_init(
                DOMAIN, context={"source": "user"}, data=CREDENTIALS
            )
        )
        await started.wait()
        (flow,) = hass.config_entries.flow.async_progress_by_handler(
            DOMAIN, include_uninitialized=True
        )
        hass.config_entries.flow.async_abort(flow["flow_id"])
        assert detach.call_count == 0

        release.set()
        with suppress(UnknownFlow):
            await init
    assert detach.call_count == 1


async def test_closing_dialog_during_code_check_keeps_the_session_until_it_returns(
    hass, tokens, phone_sign_in
):
    started = asyncio.Event()
    release = asyncio.Event()
    closed_during_check = None

    async def slow_verify(self, code):
        nonlocal closed_during_check
        started.set()
        await release.wait()
        closed_during_check = self.session.closed
        return tokens

    with (
        patch(
            "custom_components.subzero.config_flow.SubZeroLogin.verify_mfa_code",
            autospec=True,
            side_effect=slow_verify,
        ),
        patch("custom_components.subzero.api.SubZeroClient.appliances", return_value=APPLIANCES),
        patch.object(
            aiohttp.ClientSession, "detach", autospec=True, wraps=aiohttp.ClientSession.detach
        ) as detach,
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}, data=CREDENTIALS
        )
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"method": "onewaysms"}
        )
        check = asyncio.ensure_future(
            hass.config_entries.flow.async_configure(result["flow_id"], {"code": "123456"})
        )
        await started.wait()
        hass.config_entries.flow.async_abort(result["flow_id"])
        assert detach.call_count == 0

        release.set()
        with suppress(UnknownFlow):
            await check
    assert closed_during_check is False
    assert detach.call_count == 1


@pytest.mark.parametrize("appliances", [[], [Appliance("hood", "Kitchen", None, is_hood=True)]])
async def test_no_appliances(hass, tokens, appliances):
    with (
        patch("custom_components.subzero.config_flow.SubZeroLogin.login", return_value=tokens),
        patch("custom_components.subzero.api.SubZeroClient.appliances", return_value=appliances),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}, data=CREDENTIALS
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_appliances"


@pytest.mark.parametrize("renewal", [False, True])
async def test_setup_reads_only_the_appliance_list_without_content_as_empty(
    hass, tokens, aioclient_mock, renewal
):
    aioclient_mock.get(API_BASE + "/consumerapp/user/devices", status=204)
    aioclient_mock.post(TOKEN_URL, status=204)
    if renewal:
        tokens = make_tokens(expires_in=-1)
    with patch("custom_components.subzero.config_flow.SubZeroLogin.login", return_value=tokens):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}, data=CREDENTIALS
        )
    assert aioclient_mock.call_count == 1
    if renewal:
        assert result["type"] is FlowResultType.FORM
        assert result["errors"] == {"base": "cannot_connect"}
    else:
        assert result["type"] is FlowResultType.ABORT
        assert result["reason"] == "no_appliances"


async def test_hoods_are_omitted_from_setup_and_configure(hass, tokens):
    appliances = [*APPLIANCES, Appliance("hood", "Kitchen", None, is_hood=True)]
    with (
        patch("custom_components.subzero.config_flow.SubZeroLogin.login", return_value=tokens),
        patch("custom_components.subzero.api.SubZeroClient.appliances", return_value=appliances),
    ):
        setup = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}, data=CREDENTIALS
        )
        entry = MockConfigEntry(
            domain=DOMAIN,
            version=2,
            data={
                "tokens": token_state(tokens),
                "devices": {**DEVICES, "hood": {"name": "Kitchen"}},
            },
        )
        entry.add_to_hass(hass)
        options = await hass.config_entries.options.async_init(entry.entry_id)
    for result in (setup, options):
        schema = result["data_schema"]
        assert schema({})["device_ids"] == list(DEVICES)
        selector = next(iter(schema.schema.values()))
        assert [item["value"] for item in selector.config["options"]] == list(DEVICES)


async def test_an_abandoned_setup_dialog_does_not_block_a_new_one(hass, tokens):
    flows = hass.config_entries.flow
    with (
        patch("custom_components.subzero.config_flow.SubZeroLogin.login", return_value=tokens),
        patch("custom_components.subzero.api.SubZeroClient.appliances", return_value=APPLIANCES),
        patch("custom_components.subzero.async_setup_entry", return_value=True),
    ):
        abandoned, result = [
            await flows.async_init(DOMAIN, context={"source": "user"}, data=CREDENTIALS)
            for _ in range(2)
        ]
        assert abandoned["step_id"] == result["step_id"] == "device"
        result = await flows.async_configure(result["flow_id"], {"device_ids": list(DEVICES)})
        await hass.async_block_till_done()
        assert result["type"] is FlowResultType.CREATE_ENTRY
        assert not flows.async_progress()
        with pytest.raises(UnknownFlow):
            await flows.async_configure(abandoned["flow_id"], {"device_ids": list(DEVICES)})
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


@pytest.mark.parametrize(("legacy", "malformed"), [(True, False), (False, False), (False, True)])
async def test_second_setup_of_the_same_account_aborts(hass, tokens, legacy, malformed):
    data = {"tokens": {} if malformed else token_state(tokens)}
    data.update({"device_id": "test-fridge"} if legacy else {"devices": DEVICES})
    MockConfigEntry(
        domain=DOMAIN,
        unique_id="test-fridge" if legacy else "test-owner",
        version=1 if legacy else 2,
        data=data,
    ).add_to_hass(hass)
    with (
        patch("custom_components.subzero.config_flow.SubZeroLogin.login", return_value=tokens),
        patch("custom_components.subzero.api.SubZeroClient.appliances") as appliances,
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "user"}, data=CREDENTIALS
        )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    appliances.assert_not_awaited()


@pytest.mark.parametrize("source", ["reauth", "reconfigure"])
@pytest.mark.parametrize("legacy", [False, True])
@pytest.mark.parametrize("wrong_account", [False, True])
async def test_signing_in_again_keeps_the_appliance_selection(
    hass, tokens, wrong_account, legacy, source
):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="test-fridge" if legacy else "test-owner",
        version=2,
        data={"devices": DEVICES, "tokens": token_state(tokens)},
        options={"devices": {"test-oven": DEVICES["test-oven"]}},
    )
    entry.add_to_hass(hass)
    renewed = make_tokens(
        "someone-else" if wrong_account else "test-owner", refresh_token="renewed"
    )
    with (
        patch("custom_components.subzero.config_flow.SubZeroLogin.login", return_value=renewed),
        patch("custom_components.subzero.async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": source, "entry_id": entry.entry_id},
            data=entry.data if source == "reauth" else None,
        )
        result = await hass.config_entries.flow.async_configure(result["flow_id"], CREDENTIALS)
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == ("wrong_account" if wrong_account else f"{source}_successful")
    assert entry.data["tokens"] == token_state(tokens if wrong_account else renewed)
    assert entry.options["devices"] == {"test-oven": DEVICES["test-oven"]}
    if not wrong_account:
        assert entry.data["username"] == CREDENTIALS["username"]


async def test_reconfigure_shows_local_sign_in_date_and_keeps_the_form_on_error(hass, tokens):
    await hass.config.async_set_time_zone("America/Los_Angeles")
    tokens["id_token"] = jwt.encode(
        {
            "mergedId": "test-owner",
            "auth_time": int(datetime(2026, 12, 2, 2, tzinfo=UTC).timestamp()),
            "exp": 1900000000,
        },
        "synthetic-key-for-tests-only-32-bytes",
        algorithm="HS256",
    )
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        data={
            "tokens": token_state(tokens),
            "devices": DEVICES,
            "username": CREDENTIALS["username"],
        },
    )
    entry.add_to_hass(hass)
    assert entry.supports_reconfigure
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "reconfigure", "entry_id": entry.entry_id}
    )
    assert result["step_id"] == "reconfigure"
    assert result["description_placeholders"]["last_sign_in"] == "2026-12-01"
    fields = {field.schema: field for field in result["data_schema"].schema}
    assert fields["username"].description["suggested_value"] == CREDENTIALS["username"]
    assert not fields["password"].description
    with patch("custom_components.subzero.config_flow.SubZeroLogin.login", side_effect=InvalidAuth):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], CREDENTIALS)
    assert result["step_id"] == "reconfigure"
    assert result["errors"] == {"base": "invalid_auth"}
    assert entry.data["tokens"] == token_state(tokens)


@pytest.mark.parametrize("source", ["reauth", "reconfigure"])
async def test_signing_in_again_reloads_once_and_ignores_a_late_renewal(hass, loaded, source):
    entry, _, _, _, factory = loaded
    save_old = factory.call_args.args[3]
    renewed = make_tokens(refresh_token="renewed")
    with patch("custom_components.subzero.config_flow.SubZeroLogin.login", return_value=renewed):
        result = await hass.config_entries.flow.async_init(
            DOMAIN,
            context={"source": source, "entry_id": entry.entry_id},
            data=entry.data if source == "reauth" else None,
        )
        if source == "reconfigure":
            assert result["description_placeholders"]["last_sign_in"] == "Unknown"
        result = await hass.config_entries.flow.async_configure(result["flow_id"], CREDENTIALS)
        await save_old(token_state(make_tokens(refresh_token="late")))
        await hass.async_block_till_done()
    assert result["reason"] == f"{source}_successful"
    assert entry.data["tokens"] == token_state(renewed)
    assert entry.state is ConfigEntryState.LOADED
    assert factory.call_count == 2
    assert factory.call_args.args[2] == token_state(renewed)


async def test_configure_renewals_cannot_overwrite_a_new_sign_in(hass, tokens):
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, data={"devices": DEVICES, "tokens": token_state(tokens)}
    )
    entry.add_to_hass(hass)
    with patch("custom_components.subzero.config_flow.SubZeroClient") as factory:
        factory.return_value.appliances = AsyncMock(return_value=APPLIANCES)
        await hass.config_entries.options.async_init(entry.entry_id)
    save = factory.call_args.args[3]
    for value in ("first", "second"):
        await save(token_state(make_tokens(refresh_token=value)))
        assert entry.data["tokens"]["refresh_token"] == value
    new = token_state(make_tokens(refresh_token="new"))
    hass.config_entries.async_update_entry(entry, data={**entry.data, "tokens": new})
    await save(token_state(make_tokens(refresh_token="late")))
    assert entry.data["tokens"] == new


async def test_reauth_without_saved_account_identity_is_rejected(hass, tokens):
    entry = MockConfigEntry(
        domain=DOMAIN, unique_id=None, version=2, data={"devices": DEVICES, "tokens": {}}
    )
    entry.add_to_hass(hass)
    with patch("custom_components.subzero.config_flow.SubZeroLogin.login", return_value=tokens):
        result = await hass.config_entries.flow.async_init(
            DOMAIN, context={"source": "reauth", "entry_id": entry.entry_id}, data=entry.data
        )
        result = await hass.config_entries.flow.async_configure(result["flow_id"], CREDENTIALS)
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_account"
    assert entry.data["tokens"] == {}


@pytest.mark.parametrize(
    ("username", "title", "expected"),
    [
        ("saved@example.test", "Renamed account", "saved@example.test"),
        (None, "original@example.test", "original@example.test"),
        (None, "Kitchen", None),
        (None, "Kitchen @ home", None),
    ],
)
async def test_reauth_suggests_the_saved_email(hass, tokens, username, title, expected):
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        title=title,
        data={
            "devices": DEVICES,
            "tokens": token_state(tokens),
            **({"username": username} if username else {}),
        },
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": "reauth", "entry_id": entry.entry_id}, data=entry.data
    )
    fields = {field.schema: field for field in result["data_schema"].schema}
    assert fields["username"].description.get("suggested_value") == expected
    assert not fields["password"].description
    with patch(
        "custom_components.subzero.config_flow.SubZeroLogin.login",
        side_effect=InvalidAuth("Rejected"),
    ):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], CREDENTIALS)
    fields = {field.schema: field for field in result["data_schema"].schema}
    assert fields["username"].description["suggested_value"] == CREDENTIALS["username"]
    assert not fields["password"].description


@pytest.mark.parametrize("error", [ApiError("Unavailable"), RateLimited(300)])
async def test_options_list_failure_is_retryable(hass, tokens, error):
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, data={"tokens": token_state(tokens), "devices": {}}
    )
    entry.add_to_hass(hass)
    with patch(
        "custom_components.subzero.api.SubZeroClient.appliances", side_effect=[error, APPLIANCES]
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        assert result["type"] is FlowResultType.FORM
        # With nothing saved to show, the error says so.
        kind = "rate_limited" if isinstance(error, RateLimited) else "cannot_connect"
        assert result["errors"] == {"base": f"{kind}_no_saved"}
        assert not result["data_schema"].schema
        result = await hass.config_entries.options.async_configure(result["flow_id"], {})
    assert not result["errors"]
    assert result["data_schema"]({})["device_ids"] == []
    selector = next(iter(result["data_schema"].schema.values()))
    assert {option["value"] for option in selector.config["options"]} == set(DEVICES)
    assert entry.options == {}


@pytest.mark.parametrize("error", [ApiError("Unavailable"), RateLimited(300)])
@pytest.mark.parametrize("selected", [["test-fridge"], []])
async def test_options_list_failure_allows_saved_appliance_settings(hass, tokens, error, selected):
    saved = {"test-fridge": {"name": "Saved kitchen", "temperature_unit": "C"}}
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        data={"tokens": token_state(tokens), "devices": DEVICES},
        options={"devices": saved, "firebase_alerts": True, "status_poll_interval": 60},
    )
    entry.add_to_hass(hass)
    with (
        patch(
            "custom_components.subzero.api.SubZeroClient.appliances", side_effect=error
        ) as appliances,
        patch("custom_components.subzero.async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        assert result["errors"]
        assert result["data_schema"]({}) == {
            "device_ids": list(saved),
            "firebase_alerts": True,
            "status_poll_interval": "60",
        }
        result = await hass.config_entries.options.async_configure(
            result["flow_id"],
            {"device_ids": selected, "firebase_alerts": False, "status_poll_interval": "600"},
        )
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {
        "devices": {device_id: saved[device_id] for device_id in selected},
        "status_poll_interval": 600,
    }
    appliances.assert_awaited_once()


async def test_options_list_failure_limits_selection_to_available_saved_appliances(hass, tokens):
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, data={"tokens": token_state(tokens), "devices": DEVICES}
    )
    entry.add_to_hass(hass)
    MockConfigEntry(
        domain=DOMAIN,
        data={"tokens": token_state(tokens), "device_id": "test-oven", "temperature_unit": "F"},
    ).add_to_hass(hass)
    with patch(
        "custom_components.subzero.api.SubZeroClient.appliances", side_effect=ApiError("Offline")
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        schema = result["data_schema"]
        assert schema({})["device_ids"] == ["test-fridge"]
        selector = next(iter(schema.schema.values()))
        assert selector.config["options"] == [{"value": "test-fridge", "label": "Kitchen"}]
        for device_id in ("test-oven", "undiscovered"):
            with pytest.raises(InvalidData):
                await hass.config_entries.options.async_configure(
                    result["flow_id"], {"device_ids": [device_id]}
                )
        assert entry.options == {}


@pytest.mark.parametrize("malformed", [False, True])
@pytest.mark.parametrize("wrong_account", [False, True])
async def test_options_invalid_tokens_start_reauth(hass, tokens, malformed, wrong_account):
    saved = {} if malformed else token_state(tokens)
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="TEST-OWNER",
        version=2,
        data={"tokens": saved, "devices": DEVICES},
    )
    entry.add_to_hass(hass)
    with patch(
        "custom_components.subzero.api.SubZeroClient.appliances", side_effect=InvalidAuth("Expired")
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reauth_required"
    reauth = hass.config_entries.flow.async_progress_by_handler(DOMAIN)[0]
    assert reauth["context"]["source"] == "reauth"
    renewed = make_tokens(
        "someone-else" if wrong_account else "test-owner", refresh_token="renewed"
    )
    with (
        patch("custom_components.subzero.config_flow.SubZeroLogin.login", return_value=renewed),
        patch("custom_components.subzero.async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.flow.async_configure(reauth["flow_id"], CREDENTIALS)
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == ("wrong_account" if wrong_account else "reauth_successful")
    assert entry.data["tokens"] == (saved if wrong_account else token_state(renewed))
    assert entry.data["devices"] == DEVICES


async def test_options_list_keeps_selected_but_missing_appliances(hass, tokens):
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="Kitchen",
        version=2,
        data={"tokens": token_state(tokens), "devices": {"test-fridge": DEVICES["test-fridge"]}},
    )
    entry.add_to_hass(hass)
    MockConfigEntry(
        domain=DOMAIN,
        title="Legacy oven",
        data={"tokens": token_state(tokens), "device_id": "test-oven", "temperature_unit": "F"},
    ).add_to_hass(hass)
    with patch(
        "custom_components.subzero.api.SubZeroClient.appliances", return_value=[APPLIANCES[1]]
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
    schema = result["data_schema"]
    assert schema({})["device_ids"] == ["test-fridge"]
    selector = next(iter(schema.schema.values()))
    assert selector.config["options"] == [
        {"value": "test-fridge", "label": "Kitchen (not listed on account)"}
    ]
    with patch("custom_components.subzero.async_setup_entry", return_value=True):
        await hass.config_entries.options.async_configure(
            result["flow_id"], {"device_ids": ["test-fridge"]}
        )
        await hass.async_block_till_done()
    assert entry.options["devices"] == {"test-fridge": DEVICES["test-fridge"]}


async def test_options_keep_saved_appliances_when_the_list_has_no_content(
    hass, tokens, aioclient_mock
):
    aioclient_mock.get(API_BASE + "/consumerapp/user/devices", status=204)
    entry = MockConfigEntry(
        domain=DOMAIN, version=2, data={"tokens": token_state(tokens), "devices": DEVICES}
    )
    entry.add_to_hass(hass)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    assert not result["errors"]
    schema = result["data_schema"]
    assert schema({})["device_ids"] == list(DEVICES)
    selector = next(iter(schema.schema.values()))
    assert [option["label"] for option in selector.config["options"]] == [
        "Kitchen (not listed on account)",
        "Wall oven (not listed on account)",
    ]
    with patch("custom_components.subzero.async_setup_entry", return_value=True):
        await hass.config_entries.options.async_configure(
            result["flow_id"], {"device_ids": list(DEVICES)}
        )
        await hass.async_block_till_done()
    assert entry.options["devices"] == DEVICES


@pytest.mark.parametrize(
    ("saved_interval", "interval"), [(120, 0), (120, 60), (120, 120), (120, 300), (600, 600)]
)
async def test_options_save_state_check_interval(hass, tokens, saved_interval, interval):
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        data={"tokens": token_state(tokens), "devices": DEVICES},
        options={"status_poll_interval": saved_interval},
    )
    entry.add_to_hass(hass)
    with (
        patch("custom_components.subzero.api.SubZeroClient.appliances", return_value=APPLIANCES),
        patch("custom_components.subzero.async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        assert result["data_schema"]({})["status_poll_interval"] == str(saved_interval)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"device_ids": list(DEVICES), "status_poll_interval": str(interval)}
        )
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options == {"devices": DEVICES, "status_poll_interval": interval}


@pytest.mark.parametrize("enabled", [False, True])
async def test_options_toggle_firebase_alerts(hass, tokens, enabled):
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        data={"tokens": token_state(tokens), "devices": DEVICES},
        options={"firebase_alerts": not enabled},
    )
    entry.add_to_hass(hass)
    with (
        patch("custom_components.subzero.api.SubZeroClient.appliances", return_value=APPLIANCES),
        patch("custom_components.subzero.async_setup_entry", return_value=True),
    ):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        assert result["data_schema"]({})["firebase_alerts"] is not enabled
        assert result["data_schema"]({})["status_poll_interval"] == "0"
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {"device_ids": list(DEVICES), "firebase_alerts": enabled}
        )
        await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.options.get("firebase_alerts", False) is enabled
    assert entry.options["status_poll_interval"] == 0
