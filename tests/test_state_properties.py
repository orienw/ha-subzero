"""Generated sequences of appliance changes and alert deliveries."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from homeassistant.exceptions import ServiceValidationError
from hypothesis import HealthCheck, example, given, settings
from hypothesis import strategies as st

from custom_components.subzero.alert_loc_keys import ALERT_LOCATION_KEYS, RANGE_ALERT_LOCATION_KEYS
from custom_components.subzero.api import ApiError, RateLimited, StateUpdate
from custom_components.subzero.const import DOMAIN
from custom_components.subzero.coordinator import SubZeroCoordinator
from custom_components.subzero.fcm import FcmAlerts
from custom_components.subzero.state import EventTracker
from tests.common import MockConfigEntry

changes = st.tuples(
    st.sampled_from(["update", "snapshot", "missed"]),
    st.one_of(
        st.fixed_dictionaries({"ref_door_ajar": st.booleans()}),
        st.fixed_dictionaries({"ref_set_temp": st.integers(34, 45)}),
    ),
)


# Only HA's task runner is shared. Each example gets its own entry, client and coordinator.
coordinator_settings = settings(suppress_health_check=[HealthCheck.function_scoped_fixture])


@pytest.mark.parametrize("phase", ["setup", "recovery"])
@coordinator_settings
@given(channel_open=st.booleans(), during_read=st.lists(changes, min_size=1, max_size=12))
async def test_changes_during_setup_and_recovery_reads(hass, phase, channel_open, during_read):
    fridge = {"appliance_model": "BI-36U", "ref_door_ajar": False, "ref_set_temp": 38}
    published = []

    async def read(_device_id):
        nonlocal channel_open, during_read
        reply = fridge.copy()
        if not during_read:
            return reply
        for delivery, change in during_read:
            fridge.update(change)
            if delivery == "missed":
                # The change happened before the channel opened or during a reconnect.
                if channel_open:
                    coordinator.async_transport_error(ApiError("Disconnected"))
                coordinator.on_channel_opened(recover=False)
            elif delivery == "snapshot":
                coordinator.apply_update(StateUpdate(fridge.copy(), full=True))
            else:
                coordinator.apply_update(StateUpdate(change, full=False))
            channel_open = True
        during_read = []
        # Watch from the last push onward. A retry must not mask a stale publication.
        coordinator.async_add_listener(lambda: published.append(coordinator.data.copy()))
        return reply

    entry = MockConfigEntry(domain=DOMAIN)
    client = SimpleNamespace(state=read, push_connected=True)
    coordinator = SubZeroCoordinator(hass, entry, client, "fridge", {"name": "Kitchen"})
    if phase == "recovery":
        coordinator.apply_update(StateUpdate(fridge.copy(), full=True))
        coordinator.async_transport_error(ApiError("Disconnected"))
        fridge["ref_set_temp"] = 37
    if channel_open:
        coordinator.on_channel_opened(recover=False)
    if phase == "setup":
        await coordinator.async_config_entry_first_refresh()
    else:
        await coordinator.async_recover()
    assert published
    for state in published:
        assert state == fridge
    assert coordinator.live_updates_established


@coordinator_settings
@given(
    applied=st.booleans(),
    failures=st.lists(st.sampled_from(["rate limited", "reconnect", "missing model"]), max_size=5),
    target=st.sampled_from([38, 39, 40]),
)
async def test_command_after_cancellation_waits_for_a_fresh_read(hass, applied, failures, target):
    fridge = {"appliance_model": "BI-36U", "ref_set_temp": 38}
    entered = asyncio.Event()
    calls = []
    pending = iter(failures)

    async def read(_device_id):
        calls.append("read")
        match next(pending, None):
            case "rate limited":
                raise RateLimited(60)
            case "reconnect":
                coordinator.async_transport_error(ApiError("Disconnected"))
                coordinator.on_channel_opened(recover=False)
            case "missing model":
                return {"ref_set_temp": fridge["ref_set_temp"]}
        return fridge.copy()

    async def write(_device_id, key, value):
        calls.append(value)
        if not entered.is_set():
            # The appliance may have acted even though the caller never got a reply.
            if applied:
                fridge[key] = value
            entered.set()
            await asyncio.Event().wait()
        fridge[key] = value
        coordinator.apply_update(StateUpdate({key: value}, full=False))

    entry = MockConfigEntry(domain=DOMAIN)
    client = SimpleNamespace(state=read, set_property=write, push_connected=True)
    device = {"name": "Kitchen", "temperature_unit": "F"}
    coordinator = SubZeroCoordinator(hass, entry, client, "fridge", device)
    coordinator.apply_update(StateUpdate(fridge.copy(), full=True))
    first = asyncio.create_task(coordinator.async_set_properties({"ref_set_temp": 39}))
    await asyncio.wait_for(entered.wait(), 1)
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first

    for _ in failures:
        with pytest.raises(ServiceValidationError):
            await coordinator.async_set_properties({"ref_set_temp": target})
    expected = [39] + ["read"] * (len(failures) + 1)
    if target != fridge["ref_set_temp"]:
        expected.append(target)
    await coordinator.async_set_properties({"ref_set_temp": target})
    assert calls == expected
    assert coordinator.data["ref_set_temp"] == fridge["ref_set_temp"] == target


deliveries = st.tuples(
    st.integers(0, 2),  # occurrence
    st.integers(0, 1),  # sequence
    st.sampled_from([101, 102]),
    st.sampled_from(["channel", "history", "firebase"]),
)


@given(milliseconds=st.integers(-999, 999), arrivals=st.lists(deliveries, min_size=1, max_size=20))
def test_only_the_first_copy_of_each_alert_fires(milliseconds, arrivals):
    start = datetime(2026, 1, 1, tzinfo=UTC)
    tracker = EventTracker(start)
    seen = set()
    for occurrence, sequence, code, source in arrivals:
        # Leave two seconds between repeats so a Firebase copy can match only one occurrence.
        timestamp = start + timedelta(seconds=1 + 2 * occurrence)
        if source != "firebase":
            timestamp += timedelta(milliseconds=milliseconds)
        event = tracker.record(timestamp, sequence, code, source=source)
        identity = occurrence, sequence, code
        assert (event is not None) == (identity not in seen)
        seen.add(identity)


sync_attempts = st.tuples(
    st.booleans(),  # status includes the second cavity's setpoint
    st.sampled_from(["original", "rotated"]),
    st.sampled_from(
        [
            None,
            "registration reply",
            "unsubscribe",
            "unsubscribe reply",
            "subscribe",
            "subscribe reply",
        ]
    ),
)


@coordinator_settings
@given(attempts=st.lists(sync_attempts, min_size=1, max_size=8))
@example(attempts=[(False, "original", None), (True, "original", "subscribe")])
@example(attempts=[(False, "original", None), (True, "original", "subscribe reply")])
@example(attempts=[(False, "original", None), (False, "rotated", "registration reply")])
async def test_successful_alert_sync_restores_all_subscriptions(hass, attempts):
    oven_keys = {code: key for code, key in ALERT_LOCATION_KEYS.items() if 200 <= code < 300}
    subscribed = {}

    class Client:
        push_connected = True
        token = "original"

        def fail_at(self, step):
            if self.failure == step:
                self.failed = True
                raise ApiError(f"Failed at {step}")

        async def state(self, device_id):
            state = {"appliance_model": "RANGE", "appliance_type": "1.8.2.5", "cav_set_temp": 350}
            if self.second_cavity:
                state["cav2_set_temp"] = 350
            return state

        async def alert_registration(self, psid, device_id):
            return {"id": "ours", "fcmToken": self.token}

        async def register_for_alerts(self, registration, *, update):
            self.token = registration["fcmToken"]
            self.fail_at("registration reply")

        async def alert_types(self, psid, device_id):
            return set(subscribed)

        async def unsubscribe_alerts(self, psid, device_id, codes):
            self.fail_at("unsubscribe")
            for code in codes:
                del subscribed[code]
            self.fail_at("unsubscribe reply")

        async def subscribe_alerts(self, psid, device_id, keys):
            self.fail_at("subscribe")
            subscribed.update(keys)
            self.fail_at("subscribe reply")

    entry = MockConfigEntry(domain=DOMAIN, data={"fcm_registration_ids": {"oven": "ours"}})
    client = Client()
    oven = SubZeroCoordinator(hass, entry, client, "oven", {"name": "Range"})
    oven.on_channel_opened(recover=False)
    alerts = FcmAlerts(hass, entry, client, {"oven": oven})
    # Finish with a working service and the original settings, even after a partial change.
    for second_cavity, token, failure in [*attempts, (False, "original", None)]:
        client.second_cavity = second_cavity
        await oven.async_read_status()
        client.failure = failure
        client.failed = False
        healthy = await alerts._sync("own-psid", token)
        assert healthy == (not client.failed)
        if healthy:
            assert client.token == token
            expected = oven_keys | RANGE_ALERT_LOCATION_KEYS if second_cavity else oven_keys
            assert subscribed == expected
