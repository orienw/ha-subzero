"""Optional Firebase delivery, replay protection and owned subscriptions."""

import asyncio
import os
from base64 import urlsafe_b64encode
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import http_ece
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ec
from firebase_messaging import FcmPushClient, FcmRegisterConfig
from firebase_messaging.fcmpushclient import ErrorType
from firebase_messaging.fcmregister import FcmRegister
from firebase_messaging.proto.mcs_pb2 import DataMessageStanza
from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util

from custom_components.subzero import async_remove_config_entry_device, async_remove_entry, fcm
from custom_components.subzero.alert_loc_keys import ALERT_LOCATION_KEYS
from custom_components.subzero.api import ApiError, RateLimited
from custom_components.subzero.auth import InvalidAuth
from custom_components.subzero.const import DOMAIN
from custom_components.subzero.fcm import FcmAlerts, PushClient, header_parameter, parse_alert
from custom_components.subzero.repairs import async_report_firebase_alerts
from custom_components.subzero.state import EventTracker
from tests.common import (
    async_capture_events,
    async_fire_time_changed,
)

oven = pytest.mark.parametrize(
    "cloud_appliance",
    [
        {
            "appliance_model": "TEST-OVEN",
            "appliance_type": "1.15.2.5",
            "cav_set_temp": 350,
            "notifs": [],
        }
    ],
    indirect=True,
)
fridge = pytest.mark.parametrize(
    "cloud_appliance",
    [
        {
            "appliance_model": "TEST-FRIDGE",
            "appliance_type": "1.1.1.0",
            "ref_set_temp": 38,
            "ref_door_ajar": False,
            "notifs": [],
        }
    ],
    indirect=True,
)


def message(device_id="appliance", code=209, sequence=50, timestamp=None):
    when = timestamp or dt_util.utcnow() + timedelta(seconds=2)
    return {
        "data": {
            "deviceId": device_id,
            "value": str(code),
            "notifSeq": str(sequence),
            "event_time": str(int(when.timestamp() * 1000)),
        }
    }


@pytest.fixture
async def alerts(hass, cloud_appliance):
    client = cloud_appliance.client
    client.alert_registration = AsyncMock(return_value=None)
    client.register_for_alerts = AsyncMock()
    client.alert_types = AsyncMock(return_value=set())
    client.subscribe_alerts = AsyncMock()
    client.unsubscribe_alerts = AsyncMock()
    client.unsubscribe_all_alerts = AsyncMock()
    manager = FcmAlerts(
        hass, cloud_appliance.entry, client, cloud_appliance.entry.runtime_data.coordinators
    )
    yield manager
    await manager.stop()


@pytest.fixture
def push_clients(monkeypatch):
    clients = []

    class Push:
        def __init__(self, callback, config, credentials, save, **kwargs):
            self.callback = callback
            self.initial_credentials = credentials
            self.sequential_error_counters = {}
            self.credentials = credentials or {"fcm": {"registration": {"token": "test-token"}}}
            self.save = save
            self.tasks = []
            self.do_listen = False
            self.login_stalled = False
            clients.append(self)

        async def checkin_or_register(self):
            self.save(self.credentials)
            return self.credentials["fcm"]["registration"]["token"]

        async def start(self):
            self.do_listen = True
            self.tasks = [asyncio.create_task(asyncio.Event().wait())]

        async def stop(self):
            self.do_listen = False
            for task in self.tasks:
                task.cancel()

        def is_started(self):
            return self.do_listen

    monkeypatch.setattr("custom_components.subzero.fcm.PushClient", Push)
    return clients


def encrypted_message(crypto_key="dh={key}", encryption="salt={salt}", *, padded=False):
    """A Firebase data message encrypted for new credentials, as a sender builds it.

    The header formats take the sender's `key` and the `salt`, which senders leave
    unpadded.
    """
    receiver = ec.generate_private_key(ec.SECP256R1())
    sender = ec.generate_private_key(ec.SECP256R1())
    point = (serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint)
    secret, salt = os.urandom(16), os.urandom(16)

    def text(value):
        return urlsafe_b64encode(value).decode("ascii")

    credentials = {
        "gcm": {"app_id": "app"},
        "keys": {
            "private": text(
                receiver.private_bytes(
                    serialization.Encoding.DER,
                    serialization.PrivateFormat.PKCS8,
                    serialization.NoEncryption(),
                )
            ),
            "secret": text(secret),
        },
    }
    message = DataMessageStanza(
        persistent_id="1",
        raw_data=http_ece.encrypt(
            b'{"data": {"deviceId": "appliance"}}',
            salt=salt,
            private_key=sender,
            dh=receiver.public_key().public_bytes(*point),
            auth_secret=secret,
            version="aesgcm",
        ),
    )
    values = {"key": text(sender.public_key().public_bytes(*point)), "salt": text(salt)}
    if not padded:
        values = {name: value.rstrip("=") for name, value in values.items()}
    for name, value in {
        "crypto-key": crypto_key.format(**values),
        "encryption": encryption.format(**values),
        "subtype": "app",
    }.items():
        message.app_data.add(key=name, value=value)
    return credentials, message


def push_client(client_type, credentials, received):
    return client_type(
        lambda message, _id, _context: received.append(message),
        FcmRegisterConfig("project", "app", "key", "sender"),
        credentials,
    )


@pytest.mark.parametrize(
    ("header", "name", "value"),
    [
        ("dh=AAAA", "dh", "AAAA"),
        ("salt=BB==", "salt", "BB=="),
        ("dh=AAA", "dh", "AAA="),
        ("dh=AAA; p256ecdsa=CCC", "dh", "AAA="),
        ("p256ecdsa=CCC;dh=AAAAAA", "dh", "AAAAAA=="),
        ("dh=AAA,p256ecdsa=CCC", "dh", "AAA="),
        ("DH = AAA", "dh", "AAA="),
        ('salt="BB"', "salt", "BB=="),
        ("p256ecdsa=CCCC; rs=4096", "dh", None),
        ("AAAA", "dh", None),
    ],
)
def test_header_parameter_is_read_by_name_with_padding(header, name, value):
    assert header_parameter(header, name) == value


@pytest.mark.parametrize(
    ("crypto_key", "encryption"),
    [
        ("dh={key}", "salt={salt}"),
        ("dh={key}; p256ecdsa={key}", "salt={salt}"),
        ("p256ecdsa={key};dh={key}", "salt={salt}"),
        ("DH={key}", 'salt="{salt}"'),
    ],
)
async def test_push_client_reads_messages_the_library_cannot(crypto_key, encryption):
    credentials, message = encrypted_message(crypto_key, encryption)
    received = []
    with pytest.raises(ValueError):
        # Unpadded or signed keys stop firebase-messaging 0.4.5.
        push_client(FcmPushClient, credentials, received)._handle_data_message(message)
    push_client(PushClient, credentials, received)._handle_data_message(message)
    assert received == [{"data": {"deviceId": "appliance"}}]


@pytest.mark.parametrize(
    ("crypto_key", "encryption"),
    [
        ("dh={key}", "salt={salt}"),
        ("DH={key}", "SALT={salt}"),
        ("dh ={key}", "salt ={salt}"),
        # No parameter by that name, so the library's own reading stands.
        ("xx={key}", "abcd={salt}"),
    ],
)
async def test_push_client_reads_every_message_the_library_can(crypto_key, encryption):
    credentials, message = encrypted_message(crypto_key, encryption, padded=True)
    for client_type in (FcmPushClient, PushClient):
        received = []
        push_client(client_type, credentials, received)._handle_data_message(message)
        assert received == [{"data": {"deviceId": "appliance"}}]


async def test_push_client_does_not_wait_long_for_its_connection_to_close(monkeypatch):
    opened = AsyncMock(return_value=(None, None))
    monkeypatch.setattr(asyncio, "open_connection", opened)
    credentials, _ = encrypted_message()
    # The library connects through the method this client replaces.
    assert await push_client(PushClient, credentials, [])._connect()
    assert opened.await_args.kwargs["ssl_shutdown_timeout"] == 1


async def test_push_client_keeps_the_library_reading_when_it_works():
    credentials, message = encrypted_message(padded=True)
    header = message.app_data[0]
    # The library's decoder ignores stray characters that reading by name would keep.
    header.value = sent = f"{header.value[:40]} ;{header.value[40:]}"
    received = []
    push_client(PushClient, credentials, received)._handle_data_message(message)
    assert received == [{"data": {"deviceId": "appliance"}}]
    assert header.value == sent


@pytest.mark.parametrize("damage", ["payload", "key", "header"])
async def test_push_client_skips_a_message_it_cannot_read(caplog, damage):
    credentials, message = encrypted_message()
    if damage == "payload":
        message.raw_data = message.raw_data[:-1] + bytes([message.raw_data[-1] ^ 1])
    elif damage == "key":
        message.app_data[0].value = "dh=AAAA"
    else:
        del message.app_data[0]
    received = []
    # Returning lets the client acknowledge the message and keep listening.
    push_client(PushClient, credentials, received)._handle_data_message(message)
    assert received == []
    assert "Skipped a Firebase message" in caplog.text


@pytest.mark.parametrize(
    "payload",
    [
        None,
        {},
        {"data": None},
        message(sequence=-1),
        message(code="bad"),
        {
            "data": {
                "deviceId": "appliance",
                "value": "201",
                "notifSeq": "1",
                "event_time": "999999999999999999999",
            }
        },
    ],
)
def test_malformed_firebase_messages_are_ignored(payload):
    assert parse_alert(payload) is None


@oven
async def test_alerts_preserve_occurrence_and_receipt_time_without_changing_state(
    hass, cloud_appliance, alerts
):
    coordinator = cloud_appliance.coordinator
    confirmed = coordinator.confirmed_at
    timestamp = dt_util.utcnow() + timedelta(seconds=2)
    alerts._on_alert(message(timestamp=timestamp), "persistent-id", None)
    assert alerts.last_received is not None
    event = hass.states.get("event.kitchen_appliance_event")
    assert event.attributes["event_type"] == "kitchen_timer_under_one_minute"
    assert event.attributes["source"] == "firebase"
    assert (
        event.attributes["appliance_timestamp"]
        == dt_util.utc_from_timestamp(int(timestamp.timestamp() * 1000) / 1000).isoformat()
    )
    assert dt_util.parse_datetime(event.attributes["received_at"]) <= dt_util.utcnow()
    assert coordinator.data["cav_set_temp"] == 350
    assert coordinator.confirmed_at == confirmed
    for payload in (message(device_id="unselected"), {"data": None}):
        alerts._on_alert(payload, "other", None)
    assert alerts.received == 1


@oven
@pytest.mark.parametrize(
    ("sequence", "order"),
    [
        (0, ("channel", "history", "firebase")),
        (50, ("firebase", "channel", "history")),
        (0, ("history", "firebase", "channel")),
    ],
    ids=["channel-first", "firebase-first", "history-first"],
)
async def test_cross_source_copies_do_not_replay_repeated_events(
    cloud_appliance, alerts, sequence, order
):
    coordinator = cloud_appliance.coordinator
    observed = []
    coordinator.async_add_event_listener(observed.append)
    base = (dt_util.utcnow() + timedelta(seconds=2)).replace(microsecond=0)
    for index in range(2):
        instant = base + timedelta(seconds=index * 6)
        precise = instant + timedelta(milliseconds=872)
        for source in order:
            if source == "firebase":
                alerts._on_alert(message(sequence=sequence, timestamp=instant), "id", None)
            else:
                await cloud_appliance.update(
                    {
                        **cloud_appliance.state,
                        "notifs": [
                            {
                                "notif_seq": sequence,
                                "notif_type": 209,
                                "timestamp": precise.isoformat(),
                            }
                        ],
                    },
                    full=source == "history",
                )
            assert len(observed) == index + 1
        event = observed[index]
        assert event["source"] == order[0]
        assert event["sequence"] == sequence
        expected = instant if order[0] == "firebase" else precise
        assert event["appliance_timestamp"] == expected.isoformat()
    assert alerts.received == 2


@fridge
async def test_one_firebase_copy_matches_only_one_channel_alert(cloud_appliance, alerts):
    observed = []
    cloud_appliance.coordinator.async_add_event_listener(observed.append)
    instant = (dt_util.utcnow() + timedelta(seconds=2)).replace(microsecond=0)
    first = instant + timedelta(milliseconds=100)
    second = instant + timedelta(milliseconds=800)

    alerts._on_alert(message(code=101, sequence=0, timestamp=instant), "id", None)
    await cloud_appliance.update(
        {
            "notifs": [
                {"notif_seq": 0, "notif_type": 101, "timestamp": when.isoformat()}
                for when in (first, second)
            ]
        }
    )
    assert [(event["source"], event["appliance_timestamp"]) for event in observed] == [
        ("firebase", instant.isoformat()),
        ("channel", second.isoformat()),
    ]


@pytest.mark.parametrize(
    ("arrivals", "expected"),
    [
        ([("firebase", 0), ("channel", -100), ("channel", 0)], [True, False, True]),
        ([("channel", 100), ("firebase", 0), ("channel", 0)], [True, False, True]),
        ([("firebase", 0), ("channel", -100), ("history", 0)], [True, False, True]),
        ([("firebase", 0), ("channel", 0)], [True, False]),
        ([("channel", 0), ("firebase", 0), ("channel", 100)], [True, False, True]),
        ([("firebase", 0), ("firebase", 0)], [True, False]),
    ],
)
def test_alerts_at_the_exact_firebase_timestamp(arrivals, expected):
    instant = dt_util.utcnow().replace(microsecond=0)
    tracker = EventTracker(instant - timedelta(seconds=1))
    delivered = [
        tracker.record(instant + timedelta(milliseconds=offset), 0, 101, source=source) is not None
        for source, offset in arrivals
    ]
    assert delivered == expected
    assert tracker.record(instant, 0, 101, source="history") is None


@fridge
@pytest.mark.parametrize("first_source", ["channel", "firebase"])
async def test_distinct_alerts_survive_missing_copies_and_clock_skew(
    cloud_appliance, alerts, freezer, first_source
):
    observed = []
    cloud_appliance.coordinator.async_add_event_listener(observed.append)
    freezer.tick(30)
    first = dt_util.utcnow().replace(microsecond=0)

    async def channel(when):
        await cloud_appliance.update(
            {
                **cloud_appliance.state,
                "notifs": [{"notif_seq": 0, "notif_type": 101, "timestamp": when.isoformat()}],
            }
        )

    if first_source == "channel":
        await channel(first + timedelta(seconds=9))
    else:
        alerts._on_alert(message(code=101, sequence=0, timestamp=first), "first", None)

    freezer.tick(61)
    second = first + timedelta(seconds=61)
    if first_source == "channel":
        alerts._on_alert(message(code=101, sequence=0, timestamp=second), "second", None)
    else:
        await channel(second - timedelta(seconds=9))

    assert len(observed) == 2


@oven
async def test_old_alerts_are_ignored_and_late_alerts_keep_their_occurrence_time(
    hass, freezer, cloud_appliance, alerts
):
    original = dt_util.utcnow()
    alerts._on_alert(message(timestamp=original - timedelta(minutes=1)), "old", None)
    assert hass.states.get("event.kitchen_appliance_event").state == "unknown"
    freezer.tick(600)
    instant = original + timedelta(seconds=1)
    alerts._on_alert(message(timestamp=instant), "late", None)
    event = hass.states.get("event.kitchen_appliance_event")
    assert (
        event.attributes["appliance_timestamp"]
        == dt_util.utc_from_timestamp(int(instant.timestamp() * 1000) / 1000).isoformat()
    )
    assert dt_util.parse_datetime(event.attributes["received_at"]) == dt_util.utcnow()


@oven
async def test_registration_sync_reuses_our_id_and_skips_healthy_subscriptions(
    cloud_appliance, alerts
):
    client = cloud_appliance.client
    assert await alerts._sync("own-psid", "test-token")
    registration = client.register_for_alerts.await_args.args[0]
    assert registration["psid"] == "own-psid"
    assert registration["mobile_name"] is None
    assert cloud_appliance.entry.data["fcm_registration_ids"] == {"appliance": registration["id"]}
    assert await alerts._sync("own-psid", "test-token")
    client.alert_registration.assert_awaited_once()
    client.subscribe_alerts.assert_awaited_once()
    client.alert_registration.return_value = {**registration, "fcmToken": "test-token"}
    assert await alerts._sync("own-psid", "rotated-token")
    assert client.register_for_alerts.await_args.kwargs == {"update": True}
    assert client.register_for_alerts.await_args.args[0]["id"] == registration["id"]
    assert client.register_for_alerts.await_args.args[0]["fcmToken"] == "rotated-token"


@oven
@pytest.mark.parametrize("confirmed", [False, True])
async def test_registration_http_500_requires_readback_confirmation(
    cloud_appliance, alerts, confirmed
):
    client = cloud_appliance.client
    client.register_for_alerts.side_effect = ApiError("HTTP 500", status=500)
    client.alert_registration.side_effect = [
        None,
        {"id": "ours", "fcmToken": "test-token"} if confirmed else None,
    ]
    assert await alerts._sync("own-psid", "test-token") is confirmed
    assert client.subscribe_alerts.await_count == int(confirmed)
    assert "appliance" in cloud_appliance.entry.data["fcm_registration_ids"]


@oven
async def test_range_localization_changes_update_our_subscriptions(cloud_appliance, alerts):
    client = cloud_appliance.client
    assert await alerts._sync("own-psid", "token")
    client.alert_types.return_value = {code for code in ALERT_LOCATION_KEYS if code // 100 == 2}
    cloud_appliance.coordinator.data["appliance_type"] = "1.8.2.5"
    cloud_appliance.coordinator.data["cav2_set_temp"] = 350
    assert await alerts._sync("own-psid", "token")
    keys = client.subscribe_alerts.await_args.args[2]
    assert "right" in keys[201] and "left" in keys[202]
    assert "right" in keys[218] and "left" in keys[219]
    assert 201 in client.unsubscribe_alerts.await_args.args[2]


@oven
async def test_cleanup_retains_failed_ids_and_only_removes_owned_subscriptions(
    cloud_appliance, alerts
):
    client = cloud_appliance.client
    alerts._save(fcm_psid="own-psid", fcm_registration_ids={"removed-appliance": "ours"})
    client.unsubscribe_all_alerts.side_effect = [ApiError("Offline"), None]
    assert not await alerts._remove_subscriptions("own-psid", set())
    assert alerts.entry.data["fcm_registration_ids"] == {"removed-appliance": "ours"}
    assert await alerts._remove_subscriptions("own-psid", set())
    assert alerts.entry.data["fcm_registration_ids"] == {}
    assert all(
        call.args == ("own-psid", "removed-appliance")
        for call in client.unsubscribe_all_alerts.await_args_list
    )


@oven
async def test_cleanup_clears_its_error_once_it_succeeds(hass, freezer, cloud_appliance, alerts):
    alerts._save(fcm_psid="own-psid", fcm_registration_ids={"removed-appliance": "ours"})
    unsubscribe = cloud_appliance.client.unsubscribe_all_alerts
    unsubscribe.side_effect = [ApiError("Offline"), ApiError("Offline"), None]
    alerts.start_cleanup()
    await hass.async_block_till_done()
    assert alerts.last_error == "ApiError"
    await wait_a_pass(hass, freezer, 301)
    assert unsubscribe.await_count == 2
    # Each failure doubles the wait.
    await wait_a_pass(hass, freezer, 301)
    assert unsubscribe.await_count == 2
    await wait_a_pass(hass, freezer, 301)
    assert alerts.last_error is None
    assert alerts.entry.data["fcm_registration_ids"] == {}


@oven
async def test_saved_credentials_and_registration_ids_are_copied(alerts):
    ids = {"appliance": "ours"}
    credentials = {"fcm": {"registration": {"token": "old-token"}}}
    alerts._save(fcm_registration_ids=ids)
    alerts._save_credentials(credentials)
    ids.clear()
    credentials["fcm"]["registration"]["token"] = "changed"
    assert alerts.entry.data["fcm_registration_ids"] == {"appliance": "ours"}
    assert alerts.entry.data["fcm_credentials"]["fcm"]["registration"]["token"] == "old-token"


@fridge
async def test_enabling_and_disabling_starts_and_cleans_up_our_listener(
    hass, cloud_appliance, alerts, push_clients
):
    entry = cloud_appliance.entry
    account = entry.runtime_data
    coordinator = cloud_appliance.coordinator
    changes = async_capture_events(hass, "state_changed")
    entity_id = "binary_sensor.kitchen_refrigerator_door"

    async def configure(enabled):
        result = await hass.config_entries.options.async_init(entry.entry_id)
        await hass.config_entries.options.async_configure(
            result["flow_id"],
            {
                "device_ids": ["appliance"],
                "firebase_alerts": enabled,
                "status_poll_interval": "300",
            },
        )
        await hass.async_block_till_done()
        assert entry.runtime_data is account
        assert account.coordinators["appliance"] is coordinator
        assert hass.states.get(entity_id).state != "unavailable"
        return account.alerts

    assert account.alerts is None
    manager = await configure(True)
    assert manager is not None and manager.subscription_healthy
    assert len(push_clients) == 1
    own_psid = entry.data["fcm_psid"]
    assert len(own_psid) == 16
    credentials = entry.data["fcm_credentials"]
    assert credentials == push_clients[0].credentials
    await cloud_appliance.update({"ref_door_ajar": True})
    assert hass.states.get(entity_id).state == "on"
    async_report_firebase_alerts(hass, entry, "Home Assistant could not stay connected to Firebase")
    await configure(False)
    # Turning alerts off clears their repair.
    assert firebase_issue(hass, entry) is None
    assert len(push_clients) == 1
    assert not push_clients[0].do_listen
    assert all(task.done() for task in push_clients[0].tasks)
    assert entry.data["fcm_registration_ids"] == {}
    assert entry.data["fcm_credentials"] == credentials
    cloud_appliance.client.unsubscribe_all_alerts.assert_awaited_once_with(own_psid, "appliance")
    manager._on_alert(message(), "after-stop", None)
    assert manager.received == 0
    await cloud_appliance.update({"ref_door_ajar": False})
    assert hass.states.get(entity_id).state == "off"
    resumed = await configure(True)
    assert resumed is not None and resumed.subscription_healthy
    assert len(push_clients) == 2
    assert push_clients[1].initial_credentials == credentials
    assert entry.data["fcm_psid"] == own_psid
    assert not any(
        event.data["entity_id"] == entity_id
        and (event.data["new_state"] is None or event.data["new_state"].state == "unavailable")
        for event in changes
    )
    await hass.config_entries.async_unload(entry.entry_id)
    assert all(task.done() for push in push_clients for task in push.tasks)


@fridge
async def test_disabling_firebase_during_checkin_does_not_start_subscription_sync(
    hass, cloud_appliance, alerts, push_clients, monkeypatch
):
    entry = cloud_appliance.entry
    account = entry.runtime_data
    client = cloud_appliance.client
    checkin_started = asyncio.Event()
    release_checkin = asyncio.Event()

    async def delayed_checkin(push):
        checkin_started.set()
        await release_checkin.wait()
        push.save(push.credentials)
        return push.credentials["fcm"]["registration"]["token"]

    monkeypatch.setattr(
        "custom_components.subzero.fcm.PushClient.checkin_or_register", delayed_checkin
    )
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "firebase_alerts": True}
    )
    try:
        await asyncio.wait_for(checkin_started.wait(), 1)
        starting = account.alerts
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, "firebase_alerts": False}
        )
        await asyncio.wait_for(starting._stop.wait(), 1)
    finally:
        release_checkin.set()
    await asyncio.wait_for(hass.async_block_till_done(), 1)
    for request in (
        client.alert_registration,
        client.register_for_alerts,
        client.alert_types,
        client.subscribe_alerts,
        client.unsubscribe_all_alerts,
    ):
        request.assert_not_awaited()
    assert entry.runtime_data is account
    assert account.alerts is None
    assert len(push_clients) == 1
    assert not push_clients[0].do_listen
    # Stopped during check-in, so the listener never started.
    assert push_clients[0].tasks == []


@fridge
async def test_persisted_credentials_and_interval_changes_do_not_restart_firebase(
    hass, cloud_appliance, alerts, push_clients
):
    entry = cloud_appliance.entry
    account = entry.runtime_data
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "firebase_alerts": True}
    )
    await hass.async_block_till_done()
    manager = account.alerts
    assert manager is not None and manager.subscription_healthy
    manager._save_credentials({**entry.data["fcm_credentials"], "persisted": True})
    hass.config_entries.async_update_entry(
        entry,
        data={**entry.data, "tokens": {**entry.data["tokens"], "refresh_token": "renewed"}},
        options={**entry.options, "status_poll_interval": 60},
    )
    await hass.async_block_till_done()
    assert entry.runtime_data is account
    assert account.alerts is manager
    assert len(push_clients) == 1
    assert push_clients[0].do_listen
    cloud_appliance.client.subscribe_alerts.assert_awaited_once()
    cloud_appliance.client.unsubscribe_all_alerts.assert_not_awaited()


@fridge
@pytest.mark.parametrize("unload", [False, True])
async def test_firebase_changes_wait_for_stop_and_respect_unload(
    hass, cloud_appliance, alerts, push_clients, monkeypatch, unload
):
    entry = cloud_appliance.entry
    account = entry.runtime_data
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "firebase_alerts": True}
    )
    await hass.async_block_till_done()
    assert account.alerts is not None and account.alerts.subscription_healthy
    first = push_clients[0]
    stop_started = asyncio.Event()
    release_stop = asyncio.Event()
    original_stop = type(first).stop

    async def delayed_stop(push):
        if push is first:
            stop_started.set()
            await release_stop.wait()
        await original_stop(push)

    monkeypatch.setattr(type(first), "stop", delayed_stop)
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "firebase_alerts": False}
    )
    try:
        await asyncio.wait_for(stop_started.wait(), 1)
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, "firebase_alerts": True}
        )
        await asyncio.sleep(0)
        assert len(push_clients) == 1
        if unload:
            unloading = asyncio.create_task(hass.config_entries.async_unload(entry.entry_id))
            await asyncio.sleep(0)
            assert entry.state is ConfigEntryState.UNLOAD_IN_PROGRESS
    finally:
        release_stop.set()
    await asyncio.wait_for(hass.async_block_till_done(), 1)
    assert not first.do_listen
    assert all(task.done() for task in first.tasks)
    if unload:
        assert await unloading
        assert len(push_clients) == 1
        assert entry.state is ConfigEntryState.NOT_LOADED
    else:
        assert entry.runtime_data is account
        assert account.alerts.subscription_healthy
        assert len(push_clients) == 2
        assert push_clients[1].do_listen
    cloud_appliance.client.unsubscribe_all_alerts.assert_not_awaited()


@fridge
async def test_reenabling_firebase_waits_for_server_cleanup_before_subscribing(
    hass, cloud_appliance, alerts, push_clients
):
    entry = cloud_appliance.entry
    account = entry.runtime_data
    client = cloud_appliance.client
    subscribed = set()
    cleanup_started = asyncio.Event()
    release_cleanup = asyncio.Event()
    replacement_read = asyncio.Event()
    cleanup_cancelled = False
    server_cleanup = None

    async def read_subscriptions(psid, device_id):
        if cleanup_started.is_set():
            replacement_read.set()
        return set(subscribed)

    async def subscribe(psid, device_id, keys):
        subscribed.update(keys)

    async def remote_cleanup():
        await release_cleanup.wait()
        if cleanup_cancelled:
            await replacement_read.wait()
        subscribed.clear()

    async def delayed_cleanup(psid, device_id):
        nonlocal cleanup_cancelled, server_cleanup
        server_cleanup = asyncio.create_task(remote_cleanup())
        cleanup_started.set()
        try:
            await asyncio.shield(server_cleanup)
        except asyncio.CancelledError:
            cleanup_cancelled = True
            raise

    client.alert_types.side_effect = read_subscriptions
    client.subscribe_alerts.side_effect = subscribe
    client.unsubscribe_all_alerts.side_effect = delayed_cleanup
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "firebase_alerts": True}
    )
    await hass.async_block_till_done()
    assert account.alerts is not None and account.alerts.subscription_healthy
    desired = set(subscribed)
    assert desired
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "firebase_alerts": False}
    )
    try:
        await asyncio.wait_for(cleanup_started.wait(), 1)
        cleaning = account.alerts
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, "firebase_alerts": True}
        )
        await asyncio.wait_for(cleaning._stop.wait(), 1)
        await asyncio.sleep(0)
        release_cleanup.set()
        await asyncio.wait_for(hass.async_block_till_done(), 1)
        await asyncio.wait_for(server_cleanup, 1)
    finally:
        release_cleanup.set()
    assert entry.runtime_data is account
    assert account.alerts.subscription_healthy
    assert subscribed == desired
    assert len(push_clients) == 2
    assert not push_clients[0].do_listen
    assert all(task.done() for task in push_clients[0].tasks)
    assert push_clients[1].do_listen
    assert client.subscribe_alerts.await_count == 2


@fridge
async def test_disabling_firebase_waits_for_server_subscription_before_cleanup(
    hass, cloud_appliance, alerts, push_clients
):
    entry = cloud_appliance.entry
    account = entry.runtime_data
    client = cloud_appliance.client
    subscribed = set()
    subscribe_started = asyncio.Event()
    release_subscribe = asyncio.Event()
    cleanup_finished = asyncio.Event()
    subscribe_cancelled = False
    server_subscription = None

    async def remote_subscribe(keys):
        await release_subscribe.wait()
        if subscribe_cancelled:
            await cleanup_finished.wait()
        subscribed.update(keys)

    async def delayed_subscribe(psid, device_id, keys):
        nonlocal subscribe_cancelled, server_subscription
        server_subscription = asyncio.create_task(remote_subscribe(keys))
        subscribe_started.set()
        try:
            await asyncio.shield(server_subscription)
        except asyncio.CancelledError:
            subscribe_cancelled = True
            raise

    async def cleanup(psid, device_id):
        subscribed.clear()
        cleanup_finished.set()

    client.subscribe_alerts.side_effect = delayed_subscribe
    client.unsubscribe_all_alerts.side_effect = cleanup
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "firebase_alerts": True}
    )
    try:
        await asyncio.wait_for(subscribe_started.wait(), 1)
        subscribing = account.alerts
        hass.config_entries.async_update_entry(
            entry, options={**entry.options, "firebase_alerts": False}
        )
        await asyncio.wait_for(subscribing._stop.wait(), 1)
        await asyncio.sleep(0)
        release_subscribe.set()
        await asyncio.wait_for(hass.async_block_till_done(), 1)
        await asyncio.wait_for(server_subscription, 1)
    finally:
        release_subscribe.set()
    assert entry.runtime_data is account
    assert cleanup_finished.is_set()
    assert not subscribed
    assert entry.data["fcm_registration_ids"] == {}
    assert len(push_clients) == 1
    assert not push_clients[0].do_listen
    assert all(task.done() for task in push_clients[0].tasks)


@oven
async def test_a_failed_sdk_listener_is_restarted_and_all_tasks_stop(
    hass, freezer, cloud_appliance, alerts, push_clients
):
    alerts.start()
    await hass.async_block_till_done()
    first = push_clients[0]
    first.tasks[0].cancel()
    await asyncio.gather(*first.tasks, return_exceptions=True)
    freezer.tick(61)
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert len(push_clients) == 2
    await alerts.stop()
    assert all(task.done() for push in push_clients for task in push.tasks)


def firebase_issue(hass, entry):
    return ir.async_get(hass).async_get_issue(DOMAIN, f"firebase_alerts_{entry.entry_id}")


async def wait_a_pass(hass, freezer, seconds):
    freezer.tick(seconds)
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()


@fridge
async def test_refused_alert_subscriptions_raise_a_repair_until_they_work(
    hass, freezer, cloud_appliance, alerts, push_clients
):
    entry = cloud_appliance.entry
    registration = cloud_appliance.client.alert_registration
    # An earlier failure that recovered is not reported later.
    registration.side_effect = TimeoutError
    alerts.start()
    await hass.async_block_till_done()
    registration.side_effect = None
    await wait_a_pass(hass, freezer, 301)
    assert alerts.subscription_healthy
    assert alerts.last_error is None
    registration.side_effect = ApiError("Rejected")
    alerts._subscribed.clear()
    for _ in range(2):
        await wait_a_pass(hass, freezer, 61 if alerts.subscription_healthy else 301)
        assert firebase_issue(hass, entry) is None
    await wait_a_pass(hass, freezer, 301)
    assert alerts.last_error == "ApiError"
    issue = firebase_issue(hass, entry)
    assert issue is not None
    assert issue.translation_placeholders == {
        "problem": "Home Assistant could not update the alert subscriptions with Sub-Zero"
    }

    registration.side_effect = None
    await wait_a_pass(hass, freezer, 301)
    assert alerts.subscription_healthy
    assert firebase_issue(hass, entry) is None


@fridge
async def test_a_removed_appliance_that_cannot_be_unsubscribed_raises_no_repair(
    hass, freezer, caplog, cloud_appliance, alerts, push_clients
):
    entry = cloud_appliance.entry
    subscribe = cloud_appliance.client.subscribe_alerts
    unsubscribe = cloud_appliance.client.unsubscribe_all_alerts

    async def refuse(psid, device_id):
        # Subscribing comes first, so a rate limit here cannot hold it up.
        subscribe.assert_awaited_once()
        raise ApiError("Sub-Zero returned HTTP 403.", status=403)

    unsubscribe.side_effect = refuse
    alerts._save(fcm_psid="own-psid", fcm_registration_ids={"removed-appliance": "ours"})
    alerts.start()
    await hass.async_block_till_done()
    assert "removed-appliance" in entry.data["fcm_registration_ids"]
    assert "Could not remove appliance alert subscriptions: Sub-Zero returned HTTP 403." in (
        caplog.text
    )
    for count, delay in enumerate((300, 600, 1200), start=1):
        await wait_a_pass(hass, freezer, delay - 60)
        assert unsubscribe.await_count == count
        await wait_a_pass(hass, freezer, 61)
        assert unsubscribe.await_count == count + 1
    assert alerts.subscription_healthy
    assert firebase_issue(hass, entry) is None
    subscribe.assert_awaited_once()

    unsubscribe.side_effect = None
    await wait_a_pass(hass, freezer, 2401)
    assert entry.data["fcm_registration_ids"].keys() == {"appliance"}


@fridge
async def test_a_refused_firebase_registration_is_tried_again(
    hass, freezer, cloud_appliance, alerts, monkeypatch
):
    register = AsyncMock(side_effect=[None, {"token": "test-token"}])
    for name, result in {
        "gcm_check_in_and_register": {"android_id": "1", "security_token": "2"},
        "gcm_check_in": {"androidId": "1"},
        "fcm_install": {"token": "test-installation"},
    }.items():
        monkeypatch.setattr(FcmRegister, name, AsyncMock(return_value=result))
    monkeypatch.setattr(FcmRegister, "fcm_register", register)
    monkeypatch.setattr(PushClient, "start", AsyncMock())
    alerts.start()
    await hass.async_block_till_done()
    assert not alerts.subscription_healthy
    await wait_a_pass(hass, freezer, 301)
    assert register.await_count == 2
    assert alerts.subscription_healthy
    saved = cloud_appliance.entry.data["fcm_credentials"]
    assert saved["fcm"]["registration"] == {"token": "test-token"}


@fridge
async def test_a_refused_sign_in_clears_the_repair(
    hass, freezer, cloud_appliance, alerts, push_clients
):
    registration = cloud_appliance.client.alert_registration
    registration.side_effect = ApiError("Rejected")
    alerts.start()
    await hass.async_block_till_done()
    for _ in range(2):
        await wait_a_pass(hass, freezer, 301)
    assert firebase_issue(hass, cloud_appliance.entry) is not None
    registration.side_effect = InvalidAuth("Expired")
    await wait_a_pass(hass, freezer, 301)
    assert firebase_issue(hass, cloud_appliance.entry) is None


@fridge
async def test_a_refused_sign_in_during_a_sync_shows_in_diagnostics(
    hass, freezer, cloud_appliance, alerts, push_clients
):
    alerts.start()
    await hass.async_block_till_done()
    assert alerts.subscription_healthy
    cloud_appliance.client.alert_registration.side_effect = InvalidAuth("Expired")
    alerts._subscribed.clear()
    await wait_a_pass(hass, freezer, 61)
    assert (alerts.last_error, alerts.subscription_healthy) == ("InvalidAuth", False)
    assert list(cloud_appliance.entry.async_get_active_flows(hass, {"reauth"}))


@fridge
@pytest.mark.parametrize("data", [{}, {"appliance_model": "TEST-OVEN"}])
async def test_an_unidentified_appliance_raises_no_repair_and_subscribes_once_it_reports(
    hass, freezer, cloud_appliance, alerts, push_clients, data
):
    offline = SimpleNamespace(data=data, device={"name": "Wall oven"})
    alerts.coordinators = {**alerts.coordinators, "offline": offline}
    alerts.start()
    await hass.async_block_till_done()
    for _ in range(4):
        await wait_a_pass(hass, freezer, 301)
    assert alerts.subscription_healthy
    assert firebase_issue(hass, cloud_appliance.entry) is None
    subscribe = cloud_appliance.client.subscribe_alerts
    assert [call.args[1] for call in subscribe.await_args_list] == ["appliance"]
    offline.data = {"appliance_type": "1.15.2.5", "cav_set_temp": 350}
    await wait_a_pass(hass, freezer, 61)
    assert [call.args[1] for call in subscribe.await_args_list] == ["appliance", "offline"]


@fridge
async def test_a_listener_that_keeps_closing_raises_a_repair(
    hass, freezer, cloud_appliance, alerts, push_clients
):
    entry = cloud_appliance.entry
    alerts.start()
    await hass.async_block_till_done()
    for count in range(3):
        assert firebase_issue(hass, entry) is None
        push_clients[-1].tasks[0].cancel()
        await asyncio.gather(*push_clients[-1].tasks, return_exceptions=True)
        await wait_a_pass(hass, freezer, 61)
        # Each replacement syncs successfully, which alone does not show recovery.
        assert len(push_clients) == count + 2 and alerts.subscription_healthy
    issue = firebase_issue(hass, entry)
    assert issue is not None
    assert issue.translation_placeholders == {
        "problem": "Home Assistant could not stay connected to Firebase"
    }
    # A pass where the listener stays up clears it.
    await wait_a_pass(hass, freezer, 61)
    assert firebase_issue(hass, entry) is None


@fridge
async def test_a_listener_that_never_connects_raises_a_repair(
    hass, freezer, cloud_appliance, alerts, push_clients, monkeypatch
):
    entry = cloud_appliance.entry
    monkeypatch.setattr(fcm.PushClient, "is_started", lambda self: False)
    alerts.start()
    await hass.async_block_till_done()
    for count in range(3):
        assert firebase_issue(hass, entry) is None
        # The listener keeps trying to connect through a pass, then gives up.
        await wait_a_pass(hass, freezer, 61)
        push_clients[-1].tasks[0].cancel()
        await asyncio.gather(*push_clients[-1].tasks, return_exceptions=True)
        await wait_a_pass(hass, freezer, 61)
        assert len(push_clients) == count + 2 and alerts.subscription_healthy
    issue = firebase_issue(hass, entry)
    assert issue is not None
    assert issue.translation_placeholders == {
        "problem": "Home Assistant could not stay connected to Firebase"
    }
    # A pass where the listener is connected clears it.
    monkeypatch.setattr(fcm.PushClient, "is_started", lambda self: True)
    await wait_a_pass(hass, freezer, 61)
    assert firebase_issue(hass, entry) is None


@fridge
async def test_a_login_that_is_never_answered_is_restarted_and_raises_a_repair(
    hass, freezer, cloud_appliance, alerts, monkeypatch
):
    entry = cloud_appliance.entry
    alerts._save_credentials(
        {
            "gcm": {"android_id": "1", "security_token": "2"},
            "fcm": {"registration": {"token": "test-token"}},
        }
    )
    connections = []

    async def connect(host, port, ssl_context):
        connections.append(MagicMock(drain=AsyncMock(), wait_closed=AsyncMock()))
        return asyncio.StreamReader(), connections[-1]

    monkeypatch.setattr(PushClient, "_open_connection", staticmethod(connect))
    monkeypatch.setattr(PushClient, "checkin_or_register", AsyncMock(return_value="test-token"))

    async def wait_for_login(count):
        for _ in range(100_000):
            if len(connections) == count and connections[-1].write.called:
                break
            await asyncio.sleep(0)
        assert len(connections) == count
        await hass.async_block_till_done()

    alerts.start()
    await wait_for_login(1)
    # A reply can still come before the next health check.
    await wait_a_pass(hass, freezer, 59)
    assert len(connections) == 1
    for count in range(2, 5):
        assert firebase_issue(hass, entry) is None
        await wait_a_pass(hass, freezer, 61)
        await wait_for_login(count)
        connections[-2].close.assert_called()
    assert firebase_issue(hass, entry).translation_placeholders == {
        "problem": "Home Assistant could not stay connected to Firebase"
    }


@fridge
async def test_alerts_that_start_working_after_failed_setups_raise_no_repair(
    hass, freezer, cloud_appliance, alerts, push_clients, monkeypatch
):
    offline = [OSError(), OSError()]

    class Offline(fcm.PushClient):
        async def checkin_or_register(self):
            if offline:
                raise offline.pop()
            return await super().checkin_or_register()

    monkeypatch.setattr(fcm, "PushClient", Offline)
    alerts.start()
    await hass.async_block_till_done()
    await wait_a_pass(hass, freezer, 301)
    assert not offline and not alerts.subscription_healthy
    await wait_a_pass(hass, freezer, 301)
    assert alerts.subscription_healthy
    assert firebase_issue(hass, cloud_appliance.entry) is None


@fridge
async def test_device_page_removal_stops_alerts_and_keeps_the_account(
    hass, cloud_appliance, alerts, push_clients
):
    entry = cloud_appliance.entry
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "firebase_alerts": True}
    )
    await hass.async_block_till_done()
    psid = entry.data["fcm_psid"]
    device = dr.async_get(hass).async_get(cloud_appliance.device_id)
    assert await async_remove_config_entry_device(hass, entry, device)
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.options == {"devices": {}, "firebase_alerts": True, "status_poll_interval": 300}
    assert not entry.runtime_data.coordinators
    assert not push_clients[0].do_listen
    cloud_appliance.client.unsubscribe_all_alerts.assert_awaited_once_with(psid, "appliance")
    assert entry.data["fcm_registration_ids"] == {}


@fridge
async def test_deselecting_every_appliance_clears_the_alerts_repair(hass, cloud_appliance):
    entry = cloud_appliance.entry
    async_report_firebase_alerts(hass, entry, "Home Assistant could not stay connected to Firebase")
    result = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(
        result["flow_id"],
        {"device_ids": [], "firebase_alerts": True, "status_poll_interval": "300"},
    )
    await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert not entry.runtime_data.coordinators
    assert firebase_issue(hass, entry) is None


@fridge
@pytest.mark.parametrize(
    ("error", "state"),
    [
        (InvalidAuth("Expired"), ConfigEntryState.SETUP_ERROR),
        (RateLimited(600), ConfigEntryState.SETUP_RETRY),
    ],
)
async def test_a_failed_setup_clears_the_alerts_repair(
    hass, cloud_appliance, alerts, push_clients, error, state
):
    entry = cloud_appliance.entry
    hass.config_entries.async_update_entry(
        entry, options={**entry.options, "firebase_alerts": True}
    )
    await hass.async_block_till_done()
    async_report_firebase_alerts(hass, entry, "Home Assistant could not stay connected to Firebase")
    cloud_appliance.client.appliances.side_effect = error
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.state is state
    assert firebase_issue(hass, entry) is None


@fridge
async def test_disabling_the_integration_clears_the_alerts_repair(hass, cloud_appliance):
    entry = cloud_appliance.entry
    async_report_firebase_alerts(hass, entry, "Home Assistant could not stay connected to Firebase")
    await hass.config_entries.async_set_disabled_by(entry.entry_id, ConfigEntryDisabler.USER)
    await hass.async_block_till_done()
    assert firebase_issue(hass, entry) is None


@oven
async def test_removing_an_unloaded_entry_cleans_saved_subscriptions(hass, cloud_appliance, alerts):
    entry = cloud_appliance.entry
    alerts._save(fcm_psid="own-psid", fcm_registration_ids={"appliance": "ours"})
    async_report_firebase_alerts(hass, entry, "Home Assistant could not stay connected to Firebase")
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    await async_remove_entry(hass, entry)
    assert firebase_issue(hass, entry) is None
    cloud_appliance.client.unsubscribe_all_alerts.assert_awaited_once_with("own-psid", "appliance")


@oven
@pytest.mark.parametrize("registration_fails", [False, True])
async def test_rejected_gcm_credentials_are_replaced_without_changing_our_subscription_identity(
    hass, freezer, cloud_appliance, alerts, push_clients, monkeypatch, registration_fails
):
    old = {"fcm": {"registration": {"token": "rejected-token"}}}
    alerts._save_credentials(old)
    alerts.start()
    await hass.async_block_till_done()
    first = push_clients[0]
    psid = alerts.entry.data["fcm_psid"]
    ids = dict(alerts.entry.data["fcm_registration_ids"])
    first.sequential_error_counters[ErrorType.LOGIN] = 3
    first.do_listen = False
    for task in first.tasks:
        task.cancel()
    await asyncio.gather(*first.tasks, return_exceptions=True)
    if registration_fails:
        original = type(first).checkin_or_register

        async def checkin(push):
            if len(push_clients) == 2:
                raise RuntimeError("Registration temporarily failed")
            return await original(push)

        monkeypatch.setattr(type(first), "checkin_or_register", checkin)
    freezer.tick(61)
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.async_block_till_done()
    assert push_clients[1].initial_credentials is None
    if registration_fails:
        freezer.tick(301)
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done()
        assert push_clients[2].initial_credentials is None
    assert alerts.entry.data["fcm_credentials"]["fcm"]["registration"]["token"] == "test-token"
    assert alerts.entry.data["fcm_psid"] == psid
    assert alerts.entry.data["fcm_registration_ids"] == ids
