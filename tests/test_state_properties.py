"""Generated sequences of appliance changes and alert deliveries."""

import asyncio
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
from homeassistant.exceptions import ServiceValidationError
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from custom_components.subzero.api import ApiError, RateLimited, StateUpdate
from custom_components.subzero.const import DOMAIN
from custom_components.subzero.coordinator import SubZeroCoordinator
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
