"""Cloud feature coverage through Home Assistant services and appliance updates."""

import asyncio
import json
from datetime import UTC, datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call, patch

import pytest
from homeassistant.components.climate import ClimateEntityFeature
from homeassistant.config_entries import RELOAD_AFTER_UPDATE_DELAY
from homeassistant.const import UnitOfTemperature
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_system import METRIC_SYSTEM, US_CUSTOMARY_SYSTEM

from custom_components.subzero.api import (
    ApiError,
    Appliance,
    ApplianceFault,
    ApplianceOffline,
    RateLimited,
    StateUpdate,
    token_state,
)
from custom_components.subzero.auth import InvalidAuth
from custom_components.subzero.const import DOMAIN
from custom_components.subzero.controls import clock_zone
from custom_components.subzero.coordinator import SubZeroCoordinator
from custom_components.subzero.diagnostics import (
    async_get_config_entry_diagnostics,
    async_get_device_diagnostics,
)
from custom_components.subzero.sensor import DESCRIPTIONS as SENSOR_DESCRIPTIONS
from custom_components.subzero.sensor import SubZeroSensor, uptime_seconds
from tests.common import (
    MockConfigEntry,
    advance,
    async_capture_events,
    async_fire_time_changed,
    offline_entities_still_available,
    setup_channel_events,
)
from tests.test_app_rules import DUAL_ZONE_WINE
from tests.test_ice_maker import ICE_STATE

fridge_only = pytest.mark.parametrize("device", ["fridge"], ids=[pytest.HIDDEN_PARAM])
oven_only = pytest.mark.parametrize("device", ["oven"], ids=[pytest.HIDDEN_PARAM])
dishwasher_only = pytest.mark.parametrize("device", ["dishwasher"], ids=[pytest.HIDDEN_PARAM])


@pytest.fixture
def device():
    """Set up the whole account unless the test selects one device."""
    return None


@pytest.fixture
def unit_system():
    return US_CUSTOMARY_SYSTEM


@pytest.fixture
def appliance_states():
    return {
        "fridge": {
            "appliance_model": "BI-36U",
            "ref_set_temp": 38,
            "frz_set_temp": 0,
            "ref_display_temp": 37,
            "water_filter_gal_remaining": -10,
            "accent_light_level": 0,
            "max_ice_on": False,
            "max_ice_start_time": None,
            "max_ice_end_time": None,
            "high_use_start_time": None,
            "high_use_end_time": None,
            "uptime": "435:53:58",
            "ipv4_addr": "192.0.2.1",
            "device_wlan_id": "001122334455",
            "ap_ssid": "private-network",
            "appliance_serial": "private-serial",
            "remote_svc_reg_token": "private-registration",
        },
        "oven": {
            "appliance_model": "DO30PM",
            "appliance_type": "1.4.2.3",
            **{
                f"{prefix}_{key}": value
                for prefix in ("cav", "cav2")
                for key, value in {
                    "temp": 75,
                    "set_temp": 350,
                    "unit_on": False,
                    "cook_mode": 1,
                    "light_on": False,
                    "door_ajar": False,
                    "remote_ready": False,
                    "mode_change_enabled": True,
                    "probe_on": False,
                    "probe_temp": 0,
                    "probe_set_temp": 0,
                    "cook_timer_active": False,
                    "cook_timer_complete": False,
                    "cook_timer_start_time": None,
                    "cook_timer_end_time": None,
                }.items()
            },
            **{
                f"{prefix}_{key}": value
                for prefix in ("kitchen_timer", "kitchen_timer2")
                for key, value in {
                    "active": False,
                    "complete": False,
                    "start_time": None,
                    "end_time": None,
                }.items()
            },
        },
        "dishwasher": {
            "appliance_model": "DW2450WS",
            "appliance_type": "17.6.1.1",
            "wash_cycle": 2,
            "wash_status": 0,
            "wash_cycle_on": False,
            "wash_cycle_end_time": None,
            "door_ajar": False,
            "remote_ready": False,
            "rinse_aid_low": False,
            "softener_low": True,
            "service_required": False,
            "heated_dry_on": False,
            "extended_dry_on": False,
            "high_temp_wash_on": False,
            "sani_rinse_on": False,
            "top_rack_only_on": False,
            "delay_start_timer_duration": 0,
            "delay_start_timer_active": False,
            "delay_start_timer_start_time": None,
            "delay_start_timer_end_time": None,
        },
    }


@pytest.fixture
async def coordinator(hass, device, appliance_states):
    """Exercise command validation without loading the entity platforms."""
    entry = MockConfigEntry(domain=DOMAIN)
    client = SimpleNamespace(push_connected=True, set_property=AsyncMock())
    coordinator = SubZeroCoordinator(
        hass, entry, client, device, {"name": device.title(), "temperature_unit": "F"}
    )
    coordinator.apply_update(StateUpdate(appliance_states[device], full=True))
    return coordinator


@pytest.fixture
async def appliances(
    hass, tokens, request, unit_system, device, appliance_states, enable_custom_integrations
):
    hass.config.units = unit_system
    unit = getattr(request, "param", "F")
    states = appliance_states if device is None else {device: appliance_states[device]}
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=2,
        title="Account",
        data={
            "tokens": token_state(tokens),
            "devices": {key: {"name": key.title(), "temperature_unit": unit} for key in states},
        },
    )
    entry.add_to_hass(hass)
    updates = asyncio.Queue()
    # `zone` is the appliance's local time zone, when it reports times without an offset.
    behavior = {"accept": True, "push": True, "zone": None}

    def appliance_time(value):
        zone = behavior["zone"]
        return value.astimezone(zone).replace(tzinfo=None) if zone else value

    async def update(device_id, properties, *, full=False):
        if full:
            states[device_id] = dict(properties)
        else:
            states[device_id].update(properties)
        await updates.put((device_id, StateUpdate(properties, full=full)))
        await hass.async_block_till_done()

    async def watch(device_ids):
        for event in setup_channel_events(hass, device_ids):
            yield event
        while True:
            event = await updates.get()
            if isinstance(event, Exception):
                raise event
            yield event

    async def write(device_id, key, value):
        if not behavior["accept"]:
            return
        if key in {"kitchen_timer_duration", "kitchen_timer2_duration"}:
            prefix = key.removesuffix("_duration")
            start = dt_util.utcnow()
            properties = {
                f"{prefix}_active": value > 0,
                f"{prefix}_complete": False,
                f"{prefix}_start_time": appliance_time(start).isoformat() if value else None,
                f"{prefix}_end_time": appliance_time(start + timedelta(minutes=value)).isoformat()
                if value
                else None,
            }
        else:
            properties = {key: value}
            if key.endswith("_unit_on"):
                properties[key.replace("unit_on", "remote_ready")] = False
            if key == "wash_cycle_on" and value:
                properties.update(remote_ready=False, wash_status=2)
            elif key == "wash_cycle_on":
                properties["wash_status"] = 4
        states[device_id].update(properties)
        if behavior["push"]:
            await updates.put((device_id, StateUpdate(properties, full=False)))

    with patch("custom_components.subzero.SubZeroClient") as factory:
        client = factory.return_value
        client.tokens = token_state(tokens)
        client.notification_stats = {
            "received": 0,
            "ignored": 0,
            "invalid": 0,
            "last_received": None,
        }
        client.last_messages = {}
        client.channel_errors = {}
        client.appliances = AsyncMock(
            return_value=[
                Appliance(device_id, device["name"], unit)
                for device_id, device in entry.data["devices"].items()
            ]
        )
        client.push_connected = True
        client.state = AsyncMock(side_effect=lambda device_id: dict(states[device_id]))
        client.set_property = AsyncMock(side_effect=write)
        client.reset_air_filter = AsyncMock()
        client.appliance_faults = AsyncMock(return_value=[])
        client.fault_metadata = AsyncMock(return_value=None)
        client.watch = watch
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        yield SimpleNamespace(
            entry=entry,
            client=client,
            states=states,
            update=update,
            behavior=behavior,
            updates=updates,
        )
        await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()


async def test_cloud_feature_discovery_does_not_send_controls(hass, appliances):
    assert hass.states.get("sensor.fridge_water_filter_capacity_remaining").state == "-10"
    assert hass.states.get("sensor.fridge_refrigerator_display_temperature").state == "37"
    assert hass.states.get("climate.fridge_refrigerator").attributes["current_temperature"] == 37
    assert hass.states.get("climate.fridge_freezer").attributes["current_temperature"] is None
    assert hass.states.get("climate.oven_lower_oven").state == "off"
    assert hass.states.get("sensor.oven_lower_oven_temperature").state == "unknown"
    assert hass.states.get("sensor.dishwasher_wash_cycle").state == "Normal"
    assert hass.states.get("sensor.dishwasher_wash_status").state == "Idle"
    assert hass.states.get("binary_sensor.dishwasher_softener_salt_low").state == "on"
    assert hass.states.get("sensor.dishwasher_wash_cycle_end").state == "unknown"
    assert hass.states.get("button.dishwasher_start_wash_cycle").state == "unavailable"
    assert hass.states.get("number.oven_kitchen_timer_1_duration").state == "0"
    assert hass.states.get("select.fridge_accent_light").state == "Off"
    registry = er.async_get(hass)
    for entity_id in (
        "sensor.fridge_ip_address",
        "sensor.fridge_mac_address",
        "sensor.fridge_uptime",
    ):
        assert registry.async_get(entity_id).disabled_by is er.RegistryEntryDisabler.INTEGRATION
    device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, "dishwasher"), appliances.entry.entry_id
    )
    assert device.manufacturer == "Cove"
    appliances.client.set_property.assert_not_called()


@fridge_only
async def test_filter_percentages_and_display_temperatures_support_statistics(hass, appliances):
    keys = (
        "air_filter_pct_remaining",
        "water_filter_pct_remaining",
        *(f"{zone}_display_temp" for zone in ("ref", "ref2", "frz", "crisp", "wine", "wine2")),
    )
    await appliances.update("fridge", dict.fromkeys(keys, 40))
    registry = er.async_get(hass)
    for key in keys:
        entity_id = registry.async_get_entity_id("sensor", DOMAIN, f"fridge_{key}")
        assert hass.states.get(entity_id).attributes["state_class"] == "measurement"
    assert (
        "state_class"
        not in hass.states.get("sensor.fridge_water_filter_capacity_remaining").attributes
    )


@fridge_only
async def test_air_filter_reset_keeps_reported_life_until_it_changes(hass, appliances):
    entity_id = "button.fridge_reset_air_filter"
    assert hass.states.get(entity_id) is None
    await appliances.update("fridge", {"air_filter_pct_remaining": 10})
    reads = appliances.client.state.await_count
    await hass.services.async_call("button", "press", {"entity_id": entity_id}, blocking=True)
    appliances.client.reset_air_filter.assert_awaited_once_with("fridge")
    appliances.client.set_property.assert_not_awaited()
    assert appliances.client.state.await_count == reads + 1
    assert hass.states.get("sensor.fridge_air_filter_remaining").state == "10"
    await appliances.update("fridge", {"air_filter_pct_remaining": 100})
    assert hass.states.get("sensor.fridge_air_filter_remaining").state == "100"
    await appliances.update("fridge", {"appliance_model": "TEST-FRIDGE"}, full=True)
    assert hass.states.get(entity_id).state == "unavailable"


@fridge_only
async def test_cancelled_filter_reset_still_refreshes_status(hass, appliances):
    await appliances.update("fridge", {"air_filter_pct_remaining": 10})
    coordinator = appliances.entry.runtime_data.coordinators["fridge"]
    entered = asyncio.get_running_loop().create_future()
    finish = asyncio.Event()

    async def read(device_id):
        entered.set_result(asyncio.current_task())
        await finish.wait()
        return {**appliances.states[device_id], "air_filter_pct_remaining": 100}

    appliances.client.state.side_effect = read
    pending = asyncio.create_task(coordinator.async_reset_air_filter())
    refresh = await asyncio.wait_for(entered, 1)
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending

    assert coordinator.last_update_success
    finish.set()
    await refresh
    assert hass.states.get("sensor.fridge_air_filter_remaining").state == "100"
    appliances.client.reset_air_filter.assert_awaited_once_with("fridge")


@fridge_only
@pytest.mark.parametrize("error", [ApiError("Reset rejected"), InvalidAuth("Sign in again")])
async def test_air_filter_reset_reports_errors(hass, appliances, error):
    await appliances.update("fridge", {"air_filter_pct_remaining": 10})
    appliances.client.reset_air_filter.side_effect = error
    with pytest.raises(HomeAssistantError) as failure:
        await hass.services.async_call(
            "button", "press", {"entity_id": "button.fridge_reset_air_filter"}, blocking=True
        )
    assert failure.value.__cause__ is error
    appliances.client.reset_air_filter.assert_awaited_once_with("fridge")
    assert hass.states.get("sensor.fridge_air_filter_remaining").state == "10"
    if isinstance(error, InvalidAuth):
        flows = hass.config_entries.flow.async_progress_by_handler(DOMAIN)
        assert flows[0]["context"]["source"] == "reauth"


@pytest.mark.parametrize(
    "command,device", [("set", "fridge"), ("cancel", "dishwasher"), ("reset", "fridge")]
)
async def test_offline_control_stops_after_one_request(appliances, command, device):
    client = appliances.client
    coordinator = appliances.entry.runtime_data.coordinators[device]
    if command == "cancel":
        await appliances.update(device, {"wash_cycle_on": False, "wash_status": 7})
    elif command == "reset":
        await appliances.update(device, {"air_filter_pct_remaining": 10})
    write = client.reset_air_filter if command == "reset" else client.set_property
    write.side_effect = ApplianceOffline()
    client.state.reset_mock()
    with pytest.raises(HomeAssistantError, match="offline"):
        if command == "cancel":
            await coordinator.async_cancel_wash()
        elif command == "reset":
            await coordinator.async_reset_air_filter()
        else:
            await coordinator.async_set_properties({"ref_set_temp": 39})
    write.assert_awaited_once()
    client.state.assert_not_awaited()
    assert not coordinator.last_update_success
    client.retry_channel.assert_called_once_with(device)


@fridge_only
async def test_offline_control_error_wins_over_a_concurrent_snapshot(appliances):
    coordinator = appliances.entry.runtime_data.coordinators["fridge"]

    async def write(device_id, key, value):
        await appliances.update(device_id, appliances.states[device_id], full=True)
        raise ApplianceOffline()

    appliances.client.set_property.side_effect = write
    with pytest.raises(HomeAssistantError, match="offline"):
        await coordinator.async_set_properties({"ref_set_temp": 39})
    appliances.client.set_property.assert_awaited_once()
    appliances.client.retry_channel.assert_called_once_with("fridge")
    assert not coordinator.last_update_success


@fridge_only
async def test_queued_air_filter_reset_rechecks_capability(appliances):
    await appliances.update("fridge", {"air_filter_pct_remaining": 10})
    coordinator = appliances.entry.runtime_data.coordinators["fridge"]
    async with coordinator._command_lock:
        task = asyncio.create_task(coordinator.async_reset_air_filter())
        await appliances.update("fridge", {"appliance_model": "TEST-FRIDGE"}, full=True)
    with pytest.raises(ServiceValidationError, match="does not report an air filter"):
        await task
    appliances.client.reset_air_filter.assert_not_awaited()


async def test_internal_dispenser_follows_reported_capability(hass, appliances):
    entity_id = "switch.fridge_internal_water_dispenser"
    assert hass.states.get(entity_id) is None
    await appliances.update("fridge", {"internal_dispenser_enabled": False})
    assert hass.states.get(entity_id).state == "off"
    for service, value in (("turn_on", True), ("turn_off", False)):
        await hass.services.async_call("switch", service, {"entity_id": entity_id}, blocking=True)
        appliances.client.set_property.assert_awaited_with(
            "fridge", "internal_dispenser_enabled", value
        )
    await appliances.update("fridge", {"internal_dispenser_enabled": None})
    assert hass.states.get(entity_id).state == "unavailable"
    await appliances.update("oven", {"internal_dispenser_enabled": False})
    assert hass.states.get("switch.oven_internal_water_dispenser") is None


@fridge_only
async def test_extra_refrigeration_zones_follow_reported_properties(hass, appliances):
    await appliances.update(
        "fridge",
        {
            "appliance_model": "TEST-WINE-DRAWER",
            "appliance_type": "17.5.2.1",
            "ref2_set_temp": 40,
            "ref2_display_temp": 39,
            "crisp_display_temp": 37,
            "ref2_door_ajar": False,
            "wine2_door_ajar": True,
        },
        full=True,
    )
    state = hass.states.get("climate.fridge_refrigerator_drawer")
    assert state.attributes["current_temperature"] == 39
    assert state.attributes["max_temp"] == 45
    assert hass.states.get("sensor.fridge_crisper_display_temperature").state == "37"
    assert hass.states.get("binary_sensor.fridge_refrigerator_drawer_door").state == "off"
    assert hass.states.get("binary_sensor.fridge_lower_wine_storage_door").state == "on"
    await hass.services.async_call(
        "number",
        "set_value",
        {"entity_id": "number.fridge_refrigerator_drawer_setpoint", "value": 45},
        blocking=True,
    )
    appliances.client.set_property.assert_awaited_once_with("fridge", "ref2_set_temp", 45)
    assert hass.states.get("climate.fridge_refrigerator_drawer").attributes["temperature"] == 45
    with pytest.raises(ServiceValidationError, match="range"):
        await appliances.entry.runtime_data.coordinators["fridge"].async_set_properties(
            {"ref2_set_temp": 46}
        )


@fridge_only
@pytest.mark.parametrize("appliances", ["F", "C"], indirect=True)
async def test_wine_display_temperatures_survive_snapshots_and_updates(hass, appliances):
    await appliances.update(
        "fridge",
        {
            "appliance_model": "TEST-WINE",
            "wine_set_temp": 55,
            "wine2_set_temp": 45,
            "wine_display_temp": 54,
            "wine2_display_temp": 44,
        },
        full=True,
    )
    assert hass.states.get("climate.fridge_upper_wine").attributes["current_temperature"] == 54
    assert hass.states.get("climate.fridge_lower_wine").attributes["current_temperature"] == 44
    assert hass.states.get("sensor.fridge_upper_wine_display_temperature").state == "54"
    assert hass.states.get("sensor.fridge_lower_wine_display_temperature").state == "44"

    await appliances.update("fridge", {"wine_display_temp": 55, "wine2_display_temp": 45})
    assert hass.states.get("climate.fridge_upper_wine").attributes["current_temperature"] == 55
    assert hass.states.get("climate.fridge_lower_wine").attributes["current_temperature"] == 45
    appliances.client.set_property.assert_not_awaited()


@pytest.mark.parametrize(
    ("entity_id", "device", "key"),
    [
        ("switch.oven_upper_oven_light", "oven", "cav_light_on"),
        ("switch.oven_lower_oven_light", "oven", "cav2_light_on"),
        ("switch.dishwasher_heated_dry", "dishwasher", "heated_dry_on"),
        ("switch.dishwasher_extended_dry", "dishwasher", "extended_dry_on"),
        ("switch.dishwasher_high_temperature_wash", "dishwasher", "high_temp_wash_on"),
        ("switch.dishwasher_sanitize_rinse", "dishwasher", "sani_rinse_on"),
        ("switch.dishwasher_top_rack_only", "dishwasher", "top_rack_only_on"),
    ],
)
async def test_switches_send_only_the_selected_appliance_property(
    hass, appliances, entity_id, device, key
):
    for service, value, expected in (("turn_on", True, "on"), ("turn_off", False, "off")):
        await hass.services.async_call("switch", service, {"entity_id": entity_id}, blocking=True)
        appliances.client.set_property.assert_awaited_with(device, key, value)
        assert hass.states.get(entity_id).state == expected
    assert appliances.client.set_property.await_count == 2
    assert hass.states.get(entity_id.replace("switch.", "binary_sensor.")) is None


@pytest.mark.parametrize(
    ("device", "key", "entity_id", "ready"),
    [
        ("oven", "cav_unit_on", "button.oven_start_upper_oven", "cav_remote_ready"),
        ("oven", "cav2_unit_on", "button.oven_start_lower_oven", "cav2_remote_ready"),
        ("dishwasher", "wash_cycle_on", "button.dishwasher_start_wash_cycle", "remote_ready"),
    ],
)
async def test_remote_start_consumes_remote_ready(hass, appliances, device, key, entity_id, ready):
    coordinator = appliances.entry.runtime_data.coordinators[device]
    with pytest.raises(ServiceValidationError, match="Remote Ready"):
        await coordinator.async_set_properties({key: True})
    appliances.client.set_property.assert_not_called()
    await appliances.update(device, {ready: True})
    assert hass.states.get(entity_id).state != "unavailable"
    await hass.services.async_call("button", "press", {"entity_id": entity_id}, blocking=True)
    assert appliances.client.set_property.await_args_list == [call(device, key, True)]
    assert coordinator.data[key] is True
    assert coordinator.data[ready] is False
    assert hass.states.get(entity_id).state == "unavailable"


@oven_only
async def test_newer_oven_series_start_with_the_app_write_sequence(hass, appliances):
    await appliances.update("oven", {"appliance_type": "17.15.1.3", "cav_remote_ready": True})
    await hass.services.async_call(
        "button", "press", {"entity_id": "button.oven_start_upper_oven"}, blocking=True
    )
    assert appliances.client.set_property.await_args_list == [
        call("oven", "cav_cook_mode", 1),
        call("oven", "cav_unit_on", True),
        call("oven", "cav_set_temp", 350),
    ]
    assert appliances.states["oven"]["cav_unit_on"] is True
    appliances.client.set_property.reset_mock()
    await appliances.update("oven", {"cav2_remote_ready": True})
    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": "climate.oven_lower_oven", "temperature": 400, "hvac_mode": "heat"},
        blocking=True,
    )
    assert appliances.client.set_property.await_args_list == [
        call("oven", "cav2_cook_mode", 1),
        call("oven", "cav2_unit_on", True),
        call("oven", "cav2_set_temp", 400),
    ]
    assert hass.states.get("climate.oven_lower_oven").state == "heat"
    appliances.client.set_property.reset_mock()
    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": "climate.oven_lower_oven", "temperature": 425, "hvac_mode": "heat"},
        blocking=True,
    )
    appliances.client.set_property.assert_awaited_once_with("oven", "cav2_set_temp", 425)


IDLE_REMOTE_READY = {
    "appliance_type": "17.15.1.3",
    "cav_cook_mode": 0,
    "cav_set_temp": 0,
    "cav_remote_ready": True,
}


async def select_cooking_mode(hass, option):
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": "select.oven_upper_oven_cooking_mode", "option": option},
        blocking=True,
    )


@oven_only
async def test_start_sends_the_mode_and_temperature_chosen_in_remote_ready(hass, appliances):
    # An idle oven in Remote Ready reports no mode or setpoint and drops a mode sent alone.
    await appliances.update("oven", IDLE_REMOTE_READY)
    climate = "climate.oven_upper_oven"
    assert hass.states.get("button.oven_start_upper_oven").state == "unavailable"
    assert not (
        hass.states.get(climate).attributes["supported_features"]
        & ClimateEntityFeature.TARGET_TEMPERATURE
    )
    await select_cooking_mode(hass, "Convection")
    assert hass.states.get("select.oven_upper_oven_cooking_mode").state == "Convection"
    assert hass.states.get("sensor.oven_upper_oven_cooking_mode").state == "Off"
    assert hass.states.get(climate).attributes["min_temp"] == 200
    # The card offers a temperature only once there is one, so the mode brings the
    # app's default for it.
    assert hass.states.get(climate).attributes["temperature"] == 325
    assert hass.states.get("button.oven_start_upper_oven").state != "unavailable"
    await hass.services.async_call(
        "climate", "set_temperature", {"entity_id": climate, "temperature": 350}, blocking=True
    )
    assert hass.states.get(climate).attributes["temperature"] == 350
    assert hass.states.get(climate).state == "off"
    assert hass.states.get("sensor.oven_upper_oven_setpoint").state == "unknown"
    appliances.client.set_property.assert_not_called()
    assert hass.states.get("button.oven_start_upper_oven").state != "unavailable"
    await hass.services.async_call(
        "button", "press", {"entity_id": "button.oven_start_upper_oven"}, blocking=True
    )
    assert appliances.client.set_property.await_args_list == [
        call("oven", "cav_cook_mode", 8),
        call("oven", "cav_unit_on", True),
        call("oven", "cav_set_temp", 350),
    ]
    assert hass.states.get(climate).state == "heat"
    assert appliances.entry.runtime_data.coordinators["oven"].start_settings == {}


@oven_only
async def test_start_at_a_temperature_checks_the_one_supplied(hass, appliances):
    await appliances.update("oven", IDLE_REMOTE_READY)
    with pytest.raises(ServiceValidationError, match="cooking mode"):
        await hass.services.async_call(
            "climate", "turn_on", {"entity_id": "climate.oven_upper_oven"}, blocking=True
        )
    await select_cooking_mode(hass, "Warm")
    with pytest.raises(ServiceValidationError, match="range"):
        await hass.services.async_call(
            "climate",
            "set_temperature",
            {"entity_id": "climate.oven_upper_oven", "temperature": 350, "hvac_mode": "heat"},
            blocking=True,
        )
    appliances.client.set_property.assert_not_called()
    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": "climate.oven_upper_oven", "temperature": 170, "hvac_mode": "heat"},
        blocking=True,
    )
    assert appliances.client.set_property.await_args_list == [
        call("oven", "cav_cook_mode", 12),
        call("oven", "cav_unit_on", True),
        call("oven", "cav_set_temp", 170),
    ]


@oven_only
@pytest.mark.parametrize("running", [True, False])
async def test_turning_an_oven_off_with_a_temperature_sends_only_the_off(hass, appliances, running):
    if running:
        await appliances.update("oven", {"cav_unit_on": True})
    else:
        await appliances.update("oven", IDLE_REMOTE_READY)
        await select_cooking_mode(hass, "Bake")

    async def write(device_id, key, value):
        # A temperature sent here would never be confirmed.
        if key == "cav_unit_on":
            properties = {key: value, "cav_remote_ready": False}
            appliances.states[device_id].update(properties)
            await appliances.updates.put((device_id, StateUpdate(properties, full=False)))

    appliances.client.set_property.side_effect = write
    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": "climate.oven_upper_oven", "temperature": 400, "hvac_mode": "off"},
        blocking=True,
    )
    appliances.client.set_property.assert_awaited_once_with("oven", "cav_unit_on", False)
    await hass.async_block_till_done()
    assert hass.states.get("climate.oven_upper_oven").state == "off"


@oven_only
@pytest.mark.parametrize("on", [True, False])
@pytest.mark.parametrize(
    ("service", "data"),
    [
        ("climate.turn_off", {"entity_id": "climate.oven_upper_oven"}),
        (
            "climate.set_hvac_mode",
            {"entity_id": "climate.oven_upper_oven", "hvac_mode": "off"},
        ),
        (
            "climate.set_temperature",
            {"entity_id": "climate.oven_upper_oven", "temperature": 350, "hvac_mode": "off"},
        ),
        (
            "select.select_option",
            {"entity_id": "select.oven_upper_oven_cooking_mode", "option": "Off"},
        ),
    ],
)
async def test_turning_off_an_oven_that_shows_off_reads_it_first(
    hass, appliances, service, data, on
):
    # Someone started the oven, and the update never arrived.
    appliances.states["oven"]["cav_unit_on"] = on
    assert hass.states.get("climate.oven_upper_oven").state == "off"
    appliances.client.state.reset_mock()
    await hass.services.async_call(*service.split("."), data, blocking=True)
    appliances.client.state.assert_awaited_once_with("oven")
    assert appliances.client.set_property.await_args_list == (
        [call("oven", "cav_unit_on", False)] if on else []
    )
    assert not appliances.states["oven"]["cav_unit_on"]


@oven_only
async def test_turning_off_an_oven_during_an_outage_reads_it_once(hass, appliances):
    await appliances.updates.put(ApiError("Stream disconnected"))
    await hass.async_block_till_done()
    appliances.client.state.reset_mock()
    await hass.services.async_call(
        "climate", "turn_off", {"entity_id": "climate.oven_upper_oven"}, blocking=True
    )
    appliances.client.state.assert_awaited_once_with("oven")
    appliances.client.set_property.assert_not_awaited()


@oven_only
@pytest.mark.parametrize("shows_on", [True, False])
async def test_queued_oven_off_goes_by_what_shows_when_its_turn_comes(hass, appliances, shows_on):
    # The oven is on. An old update hides that, or a new one shows it, while the off waits.
    coordinator = appliances.entry.runtime_data.coordinators["oven"]
    await appliances.update("oven", {"cav_unit_on": not shows_on})
    appliances.client.state.reset_mock()
    async with coordinator._command_lock:
        off = asyncio.create_task(
            hass.services.async_call(
                "climate", "turn_off", {"entity_id": "climate.oven_upper_oven"}, blocking=True
            )
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        coordinator.apply_update(StateUpdate({"cav_unit_on": shows_on}, full=False))
        appliances.states["oven"]["cav_unit_on"] = True
    await off
    appliances.client.set_property.assert_awaited_once_with("oven", "cav_unit_on", False)
    assert appliances.client.state.await_count == (0 if shows_on else 1)


@oven_only
async def test_turning_off_an_oven_that_shows_off_fails_when_it_cannot_be_read(hass, appliances):
    appliances.client.state.side_effect = ApiError("Unavailable", status=500)
    with pytest.raises(HomeAssistantError, match="Unavailable"):
        await hass.services.async_call(
            "climate", "turn_off", {"entity_id": "climate.oven_upper_oven"}, blocking=True
        )
    appliances.client.set_property.assert_not_awaited()


@oven_only
async def test_settings_chosen_for_a_start_last_while_the_oven_stays_in_remote_ready(
    hass, appliances
):
    await appliances.update("oven", IDLE_REMOTE_READY)
    climate = "climate.oven_upper_oven"
    await select_cooking_mode(hass, "Convection")
    await hass.services.async_call(
        "climate", "set_temperature", {"entity_id": climate, "temperature": 375}, blocking=True
    )
    await select_cooking_mode(hass, "Bake")
    assert hass.states.get(climate).attributes["temperature"] == 375
    # A temperature outside the new mode's range gives way to the mode's default.
    await select_cooking_mode(hass, "Warm")
    assert hass.states.get(climate).attributes["temperature"] == 180
    assert hass.states.get(climate).attributes["max_temp"] == 200
    assert hass.states.get("button.oven_start_upper_oven").state != "unavailable"
    await appliances.update("oven", {"cav_door_ajar": True, "cav_remote_ready": False})
    assert hass.states.get("select.oven_upper_oven_cooking_mode").state == "Off"
    await appliances.update("oven", {"cav_door_ajar": False, "cav_remote_ready": True})
    assert hass.states.get("select.oven_upper_oven_cooking_mode").state == "Off"
    assert hass.states.get(climate).attributes.get("temperature") is None
    assert hass.states.get("button.oven_start_upper_oven").state == "unavailable"
    appliances.client.set_property.assert_not_called()


@oven_only
async def test_choosing_a_mode_leaves_a_reported_setpoint_that_suits_it(hass, appliances):
    await appliances.update("oven", {"appliance_type": "17.15.1.3", "cav_remote_ready": True})
    await select_cooking_mode(hass, "Roast")
    coordinator = appliances.entry.runtime_data.coordinators["oven"]
    assert coordinator.start_settings == {"cav_cook_mode": 2}
    # The oven's own setpoint stays live.
    await appliances.update("oven", {"cav_set_temp": 400})
    assert hass.states.get("climate.oven_upper_oven").attributes["temperature"] == 400
    await hass.services.async_call(
        "button", "press", {"entity_id": "button.oven_start_upper_oven"}, blocking=True
    )
    assert appliances.client.set_property.await_args_list == [
        call("oven", "cav_cook_mode", 2),
        call("oven", "cav_unit_on", True),
        call("oven", "cav_set_temp", 400),
    ]


@oven_only
async def test_start_stops_when_the_oven_drops_the_mode_before_power(hass, appliances):
    await appliances.update("oven", IDLE_REMOTE_READY)
    await select_cooking_mode(hass, "Convection")
    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": "climate.oven_upper_oven", "temperature": 350},
        blocking=True,
    )
    original = appliances.client.set_property.side_effect
    coordinator = appliances.entry.runtime_data.coordinators["oven"]

    async def write(device_id, key, value):
        if key == "cav_unit_on":
            appliances.states[device_id]["cav_cook_mode"] = 0
            coordinator.apply_update(StateUpdate({"cav_cook_mode": 0}, full=False))
            raise ApiError("Sub-Zero returned HTTP 503.")
        await original(device_id, key, value)

    appliances.client.set_property.side_effect = write
    with pytest.raises(ServiceValidationError, match="cooking mode"):
        await hass.services.async_call(
            "button", "press", {"entity_id": "button.oven_start_upper_oven"}, blocking=True
        )
    assert [args.args[1] for args in appliances.client.set_property.await_args_list] == [
        "cav_cook_mode",
        "cav_unit_on",
    ]


@oven_only
async def test_start_does_not_resend_the_mode_once_remote_ready_ends(hass, appliances):
    await appliances.update("oven", IDLE_REMOTE_READY)
    await select_cooking_mode(hass, "Convection")
    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": "climate.oven_upper_oven", "temperature": 350},
        blocking=True,
    )
    coordinator = appliances.entry.runtime_data.coordinators["oven"]

    async def write(device_id, key, value):
        appliances.states[device_id]["cav_remote_ready"] = False
        coordinator.apply_update(StateUpdate({"cav_remote_ready": False}, full=False))
        raise ApiError("Sub-Zero returned HTTP 503.")

    appliances.client.set_property.side_effect = write
    with pytest.raises(ServiceValidationError, match="Remote Ready"):
        await hass.services.async_call(
            "button", "press", {"entity_id": "button.oven_start_upper_oven"}, blocking=True
        )
    appliances.client.set_property.assert_awaited_once_with("oven", "cav_cook_mode", 8)


@oven_only
@pytest.mark.parametrize("gap", ["stream", "error", "failed refresh"])
async def test_settings_chosen_for_a_start_do_not_outlast_a_gap_in_updates(hass, appliances, gap):
    # Remote Ready can end and return unseen while updates are missed.
    await appliances.update("oven", IDLE_REMOTE_READY)
    await select_cooking_mode(hass, "Convection")
    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": "climate.oven_upper_oven", "temperature": 350},
        blocking=True,
    )
    assert hass.states.get("button.oven_start_upper_oven").state != "unavailable"
    coordinator = appliances.entry.runtime_data.coordinators["oven"]
    if gap == "stream":
        coordinator.async_transport_error(ApiError("Stream disconnected"))
        assert hass.states.get("select.oven_upper_oven_cooking_mode").state == "Off"
    elif gap == "error":
        coordinator.async_set_update_error(ApiError("Channel error"))
        # A refresh that was already running restores availability on its own.
        coordinator.last_update_success = True
        coordinator.async_update_listeners()
        assert hass.states.get("select.oven_upper_oven_cooking_mode").state == "Off"
    else:
        # Home Assistant marks a failed refresh itself.
        coordinator.last_update_success = False
    await appliances.update("oven", dict(appliances.states["oven"]), full=True)
    assert appliances.states["oven"]["cav_remote_ready"] is True
    assert hass.states.get("select.oven_upper_oven_cooking_mode").state == "Off"
    assert hass.states.get("button.oven_start_upper_oven").state == "unavailable"
    assert coordinator.start_settings == {}


@oven_only
@pytest.mark.parametrize("gap", ["stream", "channel"])
async def test_settings_for_a_start_cannot_be_chosen_while_updates_are_interrupted(
    hass, appliances, gap
):
    await appliances.update("oven", IDLE_REMOTE_READY)
    coordinator = appliances.entry.runtime_data.coordinators["oven"]
    if gap == "stream":
        appliances.client.push_connected = False
        coordinator.async_transport_error(ApiError("Stream disconnected"))
    else:
        # The oven's own channel failed, and a status read restored availability.
        coordinator._push.channel_failed(ApiError("Channel error"))
    with pytest.raises(ServiceValidationError, match="reconnecting"):
        await select_cooking_mode(hass, "Convection")
    assert coordinator.start_settings == {}
    appliances.client.set_property.assert_not_called()
    if gap == "channel":
        # An update shows the channel works again.
        await appliances.update("oven", {"cav_light_on": True})
        await select_cooking_mode(hass, "Convection")
        assert coordinator.start_settings == {"cav_cook_mode": 8, "cav_set_temp": 325}


@oven_only
@pytest.mark.parametrize(
    ("prefix", "entity_id"),
    [
        ("cav", "number.oven_upper_oven_probe_target_temperature"),
        ("cav2", "number.oven_lower_oven_probe_target_temperature"),
    ],
)
@pytest.mark.parametrize("appliances", ["F", "C"], indirect=True)
async def test_probe_target_requires_connected_probe_and_ready_cavity(
    hass, appliances, prefix, entity_id
):
    assert hass.states.get(entity_id).state == "unavailable"
    key = f"{prefix}_probe_set_temp"
    coordinator = appliances.entry.runtime_data.coordinators["oven"]
    await appliances.update("oven", {f"{prefix}_probe_on": True})
    with pytest.raises(ServiceValidationError, match="running or in Remote Ready"):
        await coordinator.async_set_properties({key: 150})
    await appliances.update("oven", {f"{prefix}_unit_on": True})
    assert hass.states.get(entity_id).state == "unknown"
    assert hass.states.get(entity_id).attributes["min"] == 120
    assert hass.states.get(entity_id).attributes["max"] == 210
    assert hass.states.get(entity_id).attributes["step"] == 5
    for value in (120, 152, 210):
        await hass.services.async_call(
            "number", "set_value", {"entity_id": entity_id, "value": value}, blocking=True
        )
        appliances.client.set_property.assert_awaited_with("oven", key, value)
        assert hass.states.get(entity_id).state == str(value)
    for value in (119, 211):
        with pytest.raises(ServiceValidationError, match="range"):
            await coordinator.async_set_properties({key: value})
    await appliances.update("oven", {f"{prefix}_probe_on": False})
    assert hass.states.get(entity_id).state == "unavailable"
    with pytest.raises(ServiceValidationError, match="Connect the probe"):
        await coordinator.async_set_properties({key: 150})
    assert appliances.client.set_property.await_count == 3


@oven_only
async def test_lower_oven_controls_leave_the_upper_oven_alone(hass, appliances):
    await appliances.update("oven", {"cav2_remote_ready": True})
    await hass.services.async_call(
        "climate",
        "set_temperature",
        {
            "entity_id": "climate.oven_lower_oven",
            "temperature": 375,
        },
        blocking=True,
    )
    assert appliances.states["oven"]["cav2_unit_on"] is False
    await hass.services.async_call(
        "select",
        "select_option",
        {
            "entity_id": "select.oven_lower_oven_cooking_mode",
            "option": "Roast",
        },
        blocking=True,
    )
    await hass.services.async_call(
        "climate", "turn_on", {"entity_id": "climate.oven_lower_oven"}, blocking=True
    )
    await hass.services.async_call(
        "select",
        "select_option",
        {
            "entity_id": "select.oven_lower_oven_cooking_mode",
            "option": "Off",
        },
        blocking=True,
    )
    assert appliances.client.set_property.await_args_list == [
        call("oven", "cav2_set_temp", 375),
        call("oven", "cav2_cook_mode", 2),
        call("oven", "cav2_unit_on", True),
        call("oven", "cav2_unit_on", False),
    ]
    assert hass.states.get("climate.oven_lower_oven").state == "off"
    assert appliances.states["oven"]["cav_set_temp"] == 350
    assert appliances.states["oven"]["cav_cook_mode"] == 1


@oven_only
@pytest.mark.parametrize(
    ("properties", "key", "value", "message"),
    [
        ({"cav2_remote_ready": True}, "cav_unit_on", True, "Remote Ready"),
        ({"cav_remote_ready": True, "cav_door_ajar": True}, "cav_unit_on", True, "door"),
        ({"cav_remote_ready": 1}, "cav_unit_on", True, "Remote Ready"),
        ({}, "cav_set_temp", 375, "running"),
        ({"cav_remote_ready": True}, "cav_set_temp", 551, "range"),
        ({"cav_remote_ready": True}, "cav_set_temp", 84, "range"),
        (
            {"cav_remote_ready": True, "cav_cook_mode": 12, "cav_set_temp": 350},
            "cav_unit_on",
            True,
            "range",
        ),
        (
            {"cav_remote_ready": True, "cav_mode_change_enabled": False},
            "cav_cook_mode",
            2,
            "mode changes",
        ),
        ({"cav_remote_ready": True}, "cav_cook_mode", 11, "control panel"),
        ({"cav_remote_ready": True}, "cav_cook_mode", 13, "supported cooking mode"),
        ({"cav_remote_ready": True, "cav_cook_mode": 3}, "cav_unit_on", True, "control panel"),
        (
            {"cav_remote_ready": True, "cav_cook_mode": 999},
            "cav_unit_on",
            True,
            "supported cooking mode",
        ),
        (
            {"cav_remote_ready": True, "cav_gourmet_mode_on": True},
            "cav_unit_on",
            True,
            "control panel",
        ),
        ({"cav_remote_ready": True, "cav_door_ajar": 1}, "cav_unit_on", True, "door"),
        *(
            (
                {"cav_remote_ready": True, "cav_set_temp": temperature},
                "cav_unit_on",
                True,
                "oven temperature",
            )
            for temperature in (0, None, True)
        ),
    ],
)
async def test_oven_interlocks_apply_below_the_entity_layer(
    coordinator, properties, key, value, message
):
    coordinator.apply_update(StateUpdate(properties, full=False))
    with pytest.raises(ServiceValidationError, match=message):
        await coordinator.async_set_properties({key: value})
    coordinator.client.set_property.assert_not_called()


@oven_only
@pytest.mark.parametrize("type_id", ["1.4.2.1", "1.15.1.5"])
async def test_ovens_without_knobs_ignore_the_mode_change_flag(appliances, type_id):
    await appliances.update(
        "oven",
        {"appliance_type": type_id, "cav_unit_on": True, "cav_mode_change_enabled": False},
    )
    coordinator = appliances.entry.runtime_data.coordinators["oven"]
    await coordinator.async_set_properties({"cav_cook_mode": 2})
    appliances.client.set_property.assert_awaited_once_with("oven", "cav_cook_mode", 2)


@oven_only
async def test_unsupported_cooking_mode_still_allows_turning_off(hass, appliances):
    assert "Eco" not in hass.states.get("select.oven_upper_oven_cooking_mode").attributes["options"]
    await appliances.update("oven", {"cav_cook_mode": 13, "cav_unit_on": True})
    assert hass.states.get("sensor.oven_upper_oven_cooking_mode").state == "unknown"
    assert hass.states.get("select.oven_upper_oven_cooking_mode").state == "unavailable"
    await hass.services.async_call(
        "climate", "turn_off", {"entity_id": "climate.oven_upper_oven"}, blocking=True
    )
    appliances.client.set_property.assert_awaited_once_with("oven", "cav_unit_on", False)


@oven_only
@pytest.mark.parametrize(
    ("type_id", "entity_id", "options"),
    [
        (
            "1.4.2.3",
            "select.oven_upper_oven_cooking_mode",
            ["Bake stone", "Convection roast", "Convection", "Dehydrate", "Warm"],
        ),
        (
            "1.3.2.1",
            "select.oven_upper_oven_cooking_mode",
            ["Bake stone", "Convection bake", "Convection roast", "Convection", "Dehydrate"],
        ),
        ("1.3.2.1", "select.oven_lower_oven_cooking_mode", ["Bake stone"]),
        ("1.15.2.4", "select.oven_lower_oven_cooking_mode", ["Warm"]),
        ("1.15.2.5", "select.oven_lower_oven_cooking_mode", ["Warm"]),
        (
            "1.8.2.0",
            "select.oven_lower_oven_cooking_mode",
            ["Convection roast", "Convection", "Dehydrate", "Warm"],
        ),
    ],
)
async def test_cooking_modes_follow_series_and_cavity(
    hass, appliances, type_id, entity_id, options
):
    await appliances.update("oven", {"appliance_type": type_id})
    assert hass.states.get(entity_id).attributes["options"] == ["Off", "Bake", "Roast", *options]


@oven_only
async def test_reported_cooking_mode_stays_listed_but_others_are_refused(hass, appliances):
    entity_id = "select.oven_upper_oven_cooking_mode"
    await appliances.update("oven", {"appliance_type": "1.15.1.3", "cav_cook_mode": 5})
    assert hass.states.get(entity_id).state == "Convection bake"
    assert "Convection bake" in hass.states.get(entity_id).attributes["options"]
    await appliances.update("oven", {"cav_cook_mode": 1})
    with pytest.raises(ServiceValidationError, match="not valid"):
        await hass.services.async_call(
            "select",
            "select_option",
            {"entity_id": entity_id, "option": "Convection bake"},
            blocking=True,
        )
    appliances.client.set_property.assert_not_awaited()


@oven_only
async def test_queued_cooking_mode_rechecks_the_offered_modes(hass, appliances):
    entity_id = "select.oven_upper_oven_cooking_mode"
    await appliances.update(
        "oven", {"appliance_type": "1.15.1.3", "cav_cook_mode": 5, "cav_unit_on": True}
    )
    coordinator = appliances.entry.runtime_data.coordinators["oven"]
    async with coordinator._command_lock:
        tasks = [
            asyncio.create_task(
                hass.services.async_call(
                    "select",
                    "select_option",
                    {"entity_id": entity_id, "option": option},
                    blocking=True,
                )
            )
            for option in ("Bake", "Convection bake")
        ]
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    await tasks[0]
    with pytest.raises(ServiceValidationError, match="supported cooking mode"):
        await tasks[1]
    appliances.client.set_property.assert_awaited_once_with("oven", "cav_cook_mode", 1)


@oven_only
@pytest.mark.parametrize(
    ("type_id", "mode", "bounds"),
    [
        ("1.3.1.1", 1, (170, 550)),
        ("1.3.1.1", 8, (120, 550)),
        ("1.3.1.1", 10, (110, 160)),
        ("1.4.1.1", 1, (200, 550)),
        ("1.4.1.1", 9, (85, 110)),
        ("1.4.1.1", 12, (140, 200)),
        ("1.4.1.1", 8, (200, 550)),
        ("1.8.1.1", 8, (200, 550)),
        ("1.15.1.1", 10, (110, 170)),
    ],
)
async def test_oven_temperature_limits_follow_series_and_mode(
    hass, appliances, type_id, mode, bounds
):
    await appliances.update(
        "oven", {"appliance_type": type_id, "cav_cook_mode": mode, "cav_unit_on": True}
    )
    state = hass.states.get("climate.oven_upper_oven")
    assert (state.attributes["min_temp"], state.attributes["max_temp"]) == bounds
    for value in bounds:
        await hass.services.async_call(
            "climate",
            "set_temperature",
            {"entity_id": "climate.oven_upper_oven", "temperature": value},
            blocking=True,
        )
        appliances.client.set_property.assert_awaited_with("oven", "cav_set_temp", value)
    coordinator = appliances.entry.runtime_data.coordinators["oven"]
    for value in (bounds[0] - 1, bounds[1] + 1):
        with pytest.raises(ServiceValidationError, match="range"):
            await coordinator.async_set_properties({"cav_set_temp": value})
    assert appliances.client.set_property.await_count == 2


@oven_only
@pytest.mark.parametrize(("series", "mode"), [(3, 12), (4, 5), (8, 5), (15, 5), (4, 3), (4, 0)])
async def test_nonadjustable_oven_modes_keep_power_controls(hass, appliances, series, mode):
    await appliances.update(
        "oven", {"appliance_type": f"1.{series}.1.1", "cav_cook_mode": mode, "cav_unit_on": True}
    )
    features = hass.states.get("climate.oven_upper_oven").attributes["supported_features"]
    assert not features & ClimateEntityFeature.TARGET_TEMPERATURE
    assert features & ClimateEntityFeature.TURN_OFF
    with pytest.raises(ServiceValidationError, match="range"):
        await appliances.entry.runtime_data.coordinators["oven"].async_set_properties(
            {"cav_set_temp": 350}
        )
    await hass.services.async_call(
        "climate", "turn_off", {"entity_id": "climate.oven_upper_oven"}, blocking=True
    )
    appliances.client.set_property.assert_awaited_once_with("oven", "cav_unit_on", False)


@oven_only
async def test_queued_start_rechecks_remote_ready(appliances):
    await appliances.update("oven", {"cav_remote_ready": True})
    coordinator = appliances.entry.runtime_data.coordinators["oven"]
    async with coordinator._command_lock:
        task = asyncio.create_task(coordinator.async_set_properties({"cav_unit_on": True}))
        await appliances.update("oven", {"cav_remote_ready": False})
    with pytest.raises(ServiceValidationError, match="Remote Ready"):
        await task
    appliances.client.set_property.assert_not_called()


@oven_only
@pytest.mark.parametrize(
    ("domain", "entity_id", "key", "requests"),
    [
        (
            "switch",
            "switch.oven_upper_oven_light",
            "cav_light_on",
            [("turn_on", {}, True), ("turn_off", {}, False)],
        ),
        (
            "climate",
            "climate.oven_upper_oven",
            "cav_set_temp",
            [("set_temperature", {"temperature": t}, t) for t in (375, 350)],
        ),
    ],
)
async def test_command_after_a_cancelled_one_reads_state_first(
    hass, appliances, domain, entity_id, key, requests
):
    await appliances.update("oven", {"cav_unit_on": True})
    appliances.behavior["push"] = False
    reading = asyncio.Event()
    finish_read = asyncio.Event()
    read = appliances.client.state.side_effect

    async def slow_read(device_id):
        reading.set()
        await finish_read.wait()
        return read(device_id)

    appliances.client.state.side_effect = slow_read
    tasks = []
    for service, data, _ in requests:
        tasks.append(
            asyncio.create_task(
                hass.services.async_call(
                    domain, service, {"entity_id": entity_id, **data}, blocking=True
                )
            )
        )
        if len(tasks) == 1:
            # Stopped while confirming, as when a script is stopped or restarted.
            await reading.wait()
            tasks[0].cancel()
            with pytest.raises(asyncio.CancelledError):
                await tasks[0]
    await asyncio.sleep(0)
    finish_read.set()
    await tasks[1]
    assert appliances.client.set_property.await_args_list == [
        call("oven", key, value) for _, _, value in requests
    ]
    assert appliances.states["oven"][key] == requests[1][2]
    # Settled again: the next command reads only to confirm its own write.
    reads = appliances.client.state.await_count
    service, data, _ = requests[0]
    await hass.services.async_call(domain, service, {"entity_id": entity_id, **data}, blocking=True)
    assert appliances.client.state.await_count == reads + 1


@oven_only
@pytest.mark.parametrize(
    "temperature,changed,writes",
    [
        (
            None,
            {"cav_cook_mode": 5},
            [("cav_cook_mode", 5), ("cav_unit_on", True), ("cav_set_temp", 350)],
        ),
        (None, {"cav_unit_on": True}, []),
        (400, {"cav_unit_on": True}, [("cav_set_temp", 400)]),
    ],
)
async def test_queued_start_uses_state_after_previous_command(
    appliances, temperature, changed, writes
):
    await appliances.update("oven", {"appliance_type": "17.15.1.3", "cav_remote_ready": True})
    coordinator = appliances.entry.runtime_data.coordinators["oven"]
    async with coordinator._command_lock:
        task = asyncio.create_task(coordinator.async_start("cav_unit_on", temperature))
        await asyncio.sleep(0)
        await appliances.update("oven", changed)
    await task
    assert appliances.client.set_property.await_args_list == [
        call("oven", key, value) for key, value in writes
    ]


@pytest.mark.parametrize(
    "device,key,ready,changed,message",
    [
        ("oven", "cav_unit_on", "cav_remote_ready", {"cav_remote_ready": False}, "Remote Ready"),
        ("oven", "cav_unit_on", "cav_remote_ready", {"cav_door_ajar": True}, "door"),
        ("dishwasher", "wash_cycle_on", "remote_ready", {"remote_ready": False}, "Remote Ready"),
        ("dishwasher", "wash_cycle_on", "remote_ready", {"door_ajar": True}, "door"),
    ],
)
async def test_start_retry_rechecks_interlocks(appliances, device, key, ready, changed, message):
    await appliances.update(device, {ready: True})
    coordinator = appliances.entry.runtime_data.coordinators[device]

    async def write(device_id, key, value):
        appliances.states[device_id].update(changed)
        coordinator.apply_update(StateUpdate(changed, full=False))

    appliances.client.set_property.side_effect = write
    with pytest.raises(ServiceValidationError, match=message):
        await coordinator.async_set_properties({key: True})
    appliances.client.set_property.assert_awaited_once_with(device, key, True)


@oven_only
@pytest.mark.parametrize("appliances", [None], indirect=True)
async def test_forced_retry_validates_a_value_that_no_longer_matches(appliances):
    await appliances.update("oven", {"cav_remote_ready": True})
    coordinator = appliances.entry.runtime_data.coordinators["oven"]

    async def write(device_id, key, value):
        appliances.states[device_id][key] = 375
        coordinator.apply_update(StateUpdate({key: 375}, full=False))
        raise ApiError("Sub-Zero returned HTTP 503.")

    appliances.client.set_property.side_effect = write
    with pytest.raises(ServiceValidationError, match="temperature unit"):
        await coordinator.async_set_properties({"cav_set_temp": 350}, force=True)
    appliances.client.set_property.assert_awaited_once_with("oven", "cav_set_temp", 350)


@oven_only
async def test_turning_off_an_armed_idle_oven_cancels_remote_ready(hass, appliances):
    await appliances.update("oven", {"cav_remote_ready": True})
    assert hass.states.get("climate.oven_upper_oven").state == "off"
    await hass.services.async_call(
        "climate", "turn_off", {"entity_id": "climate.oven_upper_oven"}, blocking=True
    )
    appliances.client.set_property.assert_awaited_once_with("oven", "cav_unit_on", False)
    assert appliances.states["oven"]["cav_remote_ready"] is False


@oven_only
async def test_off_ack_without_canceling_remote_ready_is_not_success(hass, appliances):
    await appliances.update("oven", {"cav_remote_ready": True})
    appliances.behavior["accept"] = False
    with pytest.raises(HomeAssistantError, match="did not confirm"):
        await hass.services.async_call(
            "climate", "turn_off", {"entity_id": "climate.oven_upper_oven"}, blocking=True
        )
    assert appliances.states["oven"]["cav_remote_ready"] is True
    assert appliances.client.set_property.await_count == 3


@oven_only
@pytest.mark.parametrize(
    ("key", "entity_id"),
    [
        ("kitchen_timer_duration", "number.oven_kitchen_timer_1_duration"),
        ("kitchen_timer2_duration", "number.oven_kitchen_timer_2_duration"),
    ],
)
@pytest.mark.parametrize("push", [True, False])
async def test_timer_duration_is_confirmed_from_timer_state(hass, appliances, key, entity_id, push):
    appliances.behavior["push"] = push
    reads = appliances.client.state.await_count
    assert hass.states.get(entity_id).attributes["max"] == 719
    for minutes in (0, 15, 15, 719, 0, 0):
        await hass.services.async_call(
            "number", "set_value", {"entity_id": entity_id, "value": minutes}, blocking=True
        )
        assert hass.states.get(entity_id).state == str(minutes)
    assert key not in appliances.states["oven"]
    assert appliances.client.set_property.await_args_list == [
        call("oven", key, 15),
        call("oven", key, 15),
        call("oven", key, 719),
        call("oven", key, 0),
    ]
    assert appliances.client.state.await_count == reads + (0 if push else 4)


@oven_only
@pytest.mark.parametrize(
    ("prefix", "entity_id"),
    [
        ("kitchen_timer", "number.oven_kitchen_timer_1_duration"),
        ("kitchen_timer2", "number.oven_kitchen_timer_2_duration"),
    ],
)
async def test_zero_clears_a_finished_timer(hass, appliances, prefix, entity_id):
    await appliances.update("oven", {f"{prefix}_active": False, f"{prefix}_complete": True})
    assert hass.states.get(entity_id).state == "0"
    await hass.services.async_call(
        "number", "set_value", {"entity_id": entity_id, "value": 0}, blocking=True
    )
    appliances.client.set_property.assert_awaited_once_with("oven", f"{prefix}_duration", 0)


@oven_only
async def test_zero_sends_nothing_to_an_idle_timer_with_no_completion_value(hass, appliances):
    await appliances.update("oven", {"kitchen_timer_complete": None})
    await hass.services.async_call(
        "number",
        "set_value",
        {"entity_id": "number.oven_kitchen_timer_1_duration", "value": 0},
        blocking=True,
    )
    appliances.client.set_property.assert_not_awaited()


# A Wolf M series oven reports a finished timer active until it is dismissed.
@oven_only
@pytest.mark.parametrize("active", [True, False])
@pytest.mark.parametrize(("prefix", "suffix"), [("kitchen_timer", "_1"), ("kitchen_timer2", "_2")])
async def test_dismiss_button_clears_a_finished_timer(hass, appliances, prefix, suffix, active):
    entity_id = f"button.oven_dismiss_kitchen_timer{suffix}"
    complete = f"binary_sensor.oven_kitchen_timer{suffix}_complete"
    assert hass.states.get(entity_id).state == "unavailable"
    # A completion flag alone is not enough to validate a zero-duration write.
    await appliances.update("oven", {f"{prefix}_active": None, f"{prefix}_complete": True})
    assert hass.states.get(entity_id).state == "unavailable"
    await appliances.update("oven", {f"{prefix}_active": active})
    assert hass.states.get(entity_id).state != "unavailable"
    await hass.services.async_call("button", "press", {"entity_id": entity_id}, blocking=True)
    appliances.client.set_property.assert_awaited_once_with("oven", f"{prefix}_duration", 0)
    assert hass.states.get(complete).state == "off"
    assert hass.states.get(entity_id).state == "unavailable"


@oven_only
@pytest.mark.parametrize(
    ("now", "end", "minutes", "next_tick"),
    [
        # Clocks fall back at 2:00 PDT.
        ("2026-11-01T07:30:00+00:00", "2026-11-01T02:10:00", "160", "2026-11-01T07:31:00+00:00"),
        # Clocks spring forward at 2:00 PST.
        ("2026-03-08T09:30:00+00:00", "2026-03-08T03:10:00", "40", "2026-03-08T09:31:00+00:00"),
    ],
)
async def test_countdown_follows_elapsed_time_across_daylight_saving(
    hass, freezer, appliances, now, end, minutes, next_tick
):
    await hass.config.async_set_time_zone("America/Los_Angeles")
    freezer.move_to(now)
    with patch("custom_components.subzero.number.async_track_point_in_utc_time") as track:
        await appliances.update(
            "oven", {"kitchen_timer_active": True, "kitchen_timer_end_time": end}
        )
    assert hass.states.get("number.oven_kitchen_timer_1_duration").state == minutes
    assert track.call_args.args[2] == datetime.fromisoformat(next_tick)


@oven_only
@pytest.mark.parametrize(("prefix", "suffix"), [("kitchen_timer", "_1"), ("kitchen_timer2", "_2")])
async def test_dismiss_button_stops_a_running_timer(hass, appliances, prefix, suffix):
    await hass.services.async_call(
        "number",
        "set_value",
        {"entity_id": f"number.oven_kitchen_timer{suffix}_duration", "value": 5},
        blocking=True,
    )
    await hass.services.async_call(
        "button",
        "press",
        {"entity_id": f"button.oven_dismiss_kitchen_timer{suffix}"},
        blocking=True,
    )
    assert appliances.client.set_property.await_args_list[-1] == call(
        "oven", f"{prefix}_duration", 0
    )
    assert hass.states.get(f"binary_sensor.oven_kitchen_timer{suffix}_active").state == "off"
    assert hass.states.get(f"button.oven_dismiss_kitchen_timer{suffix}").state == "unavailable"


@oven_only
async def test_dismiss_button_rechecks_a_running_timer_before_stopping_it(hass, appliances):
    await appliances.update("oven", {"kitchen_timer_active": True})
    # The status read before the write finds that someone already stopped it.
    appliances.client.push_connected = False
    appliances.states["oven"]["kitchen_timer_active"] = False
    with pytest.raises(ServiceValidationError, match="not running"):
        await hass.services.async_call(
            "button", "press", {"entity_id": "button.oven_dismiss_kitchen_timer_1"}, blocking=True
        )
    appliances.client.set_property.assert_not_awaited()


timer_dismissal = pytest.mark.parametrize(
    "dismiss",
    [
        ("button", "press", {"entity_id": "button.oven_dismiss_kitchen_timer_1"}),
        ("number", "set_value", {"entity_id": "number.oven_kitchen_timer_1_duration", "value": 0}),
    ],
    ids=["button", "duration"],
)


@oven_only
@timer_dismissal
async def test_queued_timer_dismiss_spares_a_restarted_timer(hass, appliances, dismiss):
    await appliances.update("oven", {"kitchen_timer_active": False, "kitchen_timer_complete": True})
    coordinator = appliances.entry.runtime_data.coordinators["oven"]
    async with coordinator._command_lock:
        tasks = [
            asyncio.create_task(hass.services.async_call(domain, service, data, blocking=True))
            for domain, service, data in (
                (
                    "number",
                    "set_value",
                    {"entity_id": "number.oven_kitchen_timer_1_duration", "value": 5},
                ),
                dismiss,
            )
        ]
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    await tasks[0]
    with pytest.raises(ServiceValidationError, match="has not finished"):
        await tasks[1]
    appliances.client.set_property.assert_awaited_once_with("oven", "kitchen_timer_duration", 5)


@oven_only
async def test_two_queued_zeroes_clear_a_finished_timer_once(hass, appliances):
    await appliances.update("oven", {"kitchen_timer_active": False, "kitchen_timer_complete": True})
    coordinator = appliances.entry.runtime_data.coordinators["oven"]
    async with coordinator._command_lock:
        tasks = [
            asyncio.create_task(
                hass.services.async_call(
                    "number",
                    "set_value",
                    {"entity_id": "number.oven_kitchen_timer_1_duration", "value": 0},
                    blocking=True,
                )
            )
            for _ in range(2)
        ]
        await asyncio.sleep(0)
        await asyncio.sleep(0)
    await asyncio.gather(*tasks)
    appliances.client.set_property.assert_awaited_once_with("oven", "kitchen_timer_duration", 0)
    assert hass.states.get("binary_sensor.oven_kitchen_timer_1_complete").state == "off"


@oven_only
async def test_queued_dismiss_spares_a_restart_reported_before_the_flag_clears(hass, appliances):
    ended = dt_util.utcnow() - timedelta(seconds=30)
    await appliances.update(
        "oven",
        {
            "kitchen_timer_active": True,
            "kitchen_timer_complete": True,
            "kitchen_timer_end_time": ended.isoformat(),
        },
    )
    coordinator = appliances.entry.runtime_data.coordinators["oven"]
    async with coordinator._command_lock:
        dismiss = asyncio.create_task(
            hass.services.async_call(
                "button",
                "press",
                {"entity_id": "button.oven_dismiss_kitchen_timer_1"},
                blocking=True,
            )
        )
        await asyncio.sleep(0)
        await asyncio.sleep(0)
        restarted = {"kitchen_timer_end_time": (ended + timedelta(minutes=15)).isoformat()}
        coordinator.apply_update(StateUpdate(restarted, full=False))
    with pytest.raises(ServiceValidationError, match="has not finished"):
        await dismiss
    appliances.client.set_property.assert_not_awaited()


@oven_only
@pytest.mark.parametrize(
    ("retry", "complete"),
    [(False, True), (True, True), (True, False)],
    ids=["before-write", "retry-finished", "retry-running"],
)
async def test_dismiss_recognizes_the_same_timer_end_in_utc(hass, appliances, retry, complete):
    await appliances.update(
        "oven",
        {
            "kitchen_timer_active": True,
            "kitchen_timer_complete": complete,
            "kitchen_timer_end_time": "2025-01-01T12:00:00-08:00",
        },
    )
    # The status read before the first write or after a failed one reports the same end.
    appliances.states["oven"]["kitchen_timer_end_time"] = "2025-01-01T20:00:00+00:00"
    client = appliances.client
    if retry:
        original = client.set_property.side_effect

        async def write(device_id, key, value):
            if client.set_property.await_count == 1:
                raise ApiError("Sub-Zero returned HTTP 503.")
            await original(device_id, key, value)

        client.set_property.side_effect = write
    else:
        client.push_connected = False

    await hass.services.async_call(
        "button", "press", {"entity_id": "button.oven_dismiss_kitchen_timer_1"}, blocking=True
    )
    assert client.set_property.await_args_list == [call("oven", "kitchen_timer_duration", 0)] * (
        2 if retry else 1
    )
    assert hass.states.get("binary_sensor.oven_kitchen_timer_1_complete").state == "off"


@oven_only
@timer_dismissal
@pytest.mark.parametrize("lost_ack", [False, True])
async def test_stop_retry_spares_a_new_running_timer(hass, appliances, dismiss, lost_ack):
    now = dt_util.utcnow()
    await appliances.update(
        "oven",
        {
            "kitchen_timer_active": True,
            "kitchen_timer_end_time": (now + timedelta(minutes=3)).isoformat(),
        },
    )
    client = appliances.client
    original = client.set_property.side_effect

    async def write(device_id, key, value):
        if client.set_property.await_count == 1:
            # The stop succeeded, but the next report is already for a new timer.
            appliances.states[device_id]["kitchen_timer_end_time"] = (
                now + timedelta(minutes=20)
            ).isoformat()
            if lost_ack:
                raise ApiError("No reply")
            return
        await original(device_id, key, value)

    client.set_property.side_effect = write
    with pytest.raises(HomeAssistantError, match="did not confirm"):
        await hass.services.async_call(*dismiss, blocking=True)
    client.set_property.assert_awaited_once_with("oven", "kitchen_timer_duration", 0)
    assert hass.states.get("number.oven_kitchen_timer_1_duration").state == "20"


@oven_only
@timer_dismissal
@pytest.mark.parametrize("started", ["reported", "no_end", "old_update", "same_end"])
async def test_dismiss_retry_spares_a_timer_started_since(hass, appliances, dismiss, started):
    ended = dt_util.utcnow() - timedelta(seconds=30)
    await appliances.update(
        "oven",
        {
            "kitchen_timer_active": True,
            "kitchen_timer_complete": True,
            "kitchen_timer_end_time": ended.isoformat(),
        },
    )

    async def write(device_id, key, value):
        # The timer clears, and someone starts another at the oven before the status read.
        end = None if started == "no_end" else (ended + timedelta(minutes=15)).isoformat()
        if started == "same_end":
            # The completion flag clears before the new end arrives.
            end = ended.isoformat()
        appliances.states[device_id].update(
            kitchen_timer_complete=False, kitchen_timer_end_time=end
        )

    async def read(device_id):
        if started == "old_update":
            # A delayed update from the finished timer arrives during the read.
            coordinator.apply_update(StateUpdate({"kitchen_timer_complete": True}, full=False))
        return dict(appliances.states[device_id])

    coordinator = appliances.entry.runtime_data.coordinators["oven"]
    appliances.client.state.side_effect = read
    appliances.client.set_property.side_effect = write
    with pytest.raises(HomeAssistantError, match="did not confirm"):
        await hass.services.async_call(*dismiss, blocking=True)
    appliances.client.set_property.assert_awaited_once_with("oven", "kitchen_timer_duration", 0)


@oven_only
@timer_dismissal
async def test_failed_timer_dismiss_is_not_success(hass, appliances, dismiss):
    await appliances.update("oven", {"kitchen_timer_active": False, "kitchen_timer_complete": True})
    appliances.client.set_property.side_effect = ApiError("Sub-Zero returned HTTP 503.")
    with pytest.raises(HomeAssistantError, match="HTTP 503"):
        await hass.services.async_call(*dismiss, blocking=True)
    assert hass.states.get("binary_sensor.oven_kitchen_timer_1_complete").state == "on"
    assert appliances.client.set_property.await_count == 3


@oven_only
@pytest.mark.parametrize(
    ("domain", "service", "data", "prefix", "suffix"),
    [
        (
            "button",
            "press",
            {"entity_id": "button.oven_dismiss_kitchen_timer_1"},
            "kitchen_timer",
            "1",
        ),
        (
            "number",
            "set_value",
            {"entity_id": "number.oven_kitchen_timer_2_duration", "value": 0},
            "kitchen_timer2",
            "2",
        ),
    ],
)
async def test_acknowledged_dismiss_must_clear_the_finished_timer(
    hass, appliances, domain, service, data, prefix, suffix
):
    # The cloud acknowledges the write but the appliance still reports a finished timer.
    await appliances.update("oven", {f"{prefix}_active": False, f"{prefix}_complete": True})
    appliances.behavior["accept"] = False
    with pytest.raises(HomeAssistantError, match="did not confirm"):
        await hass.services.async_call(domain, service, data, blocking=True)
    assert hass.states.get(f"binary_sensor.oven_kitchen_timer_{suffix}_complete").state == "on"
    assert appliances.client.set_property.await_count == 3


@fridge_only
@pytest.mark.parametrize("status", [401, 403])
async def test_a_refused_control_fails_at_once_without_a_sign_in_prompt(hass, appliances, status):
    appliances.client.set_property.side_effect = ApiError(
        f"Sub-Zero returned HTTP {status}.", status=status
    )
    with pytest.raises(HomeAssistantError, match=f"HTTP {status}"):
        await hass.services.async_call(
            "number",
            "set_value",
            {"entity_id": "number.fridge_refrigerator_setpoint", "value": 36},
            blocking=True,
        )
    assert appliances.client.set_property.await_count == 1
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)


async def hang(device_id, key, value):
    await asyncio.Event().wait()


@pytest.mark.parametrize(
    ("device", "update", "entity_id"),
    [
        (
            "oven",
            {"kitchen_timer_active": False, "kitchen_timer_complete": True},
            "button.oven_dismiss_kitchen_timer_1",
        ),
        (
            "dishwasher",
            {"wash_cycle_on": False, "wash_status": 5},
            "button.dishwasher_cancel_wash_cycle",
        ),
    ],
)
async def test_unanswered_resend_is_not_success(hass, appliances, device, update, entity_id):
    await appliances.update(device, update)
    appliances.client.set_property.side_effect = hang
    with pytest.raises(HomeAssistantError, match="did not confirm"):
        await hass.services.async_call("button", "press", {"entity_id": entity_id}, blocking=True)
    assert appliances.client.set_property.await_count == 3
    assert hass.states.get(entity_id).state != "unavailable"


@oven_only
async def test_resend_answered_on_retry_succeeds(hass, appliances):
    await appliances.update("oven", {"kitchen_timer_active": False, "kitchen_timer_complete": True})
    original = appliances.client.set_property.side_effect

    async def write(device_id, key, value):
        if appliances.client.set_property.await_count == 1:
            await hang(device_id, key, value)
        await original(device_id, key, value)

    appliances.client.set_property.side_effect = write
    await hass.services.async_call(
        "button", "press", {"entity_id": "button.oven_dismiss_kitchen_timer_1"}, blocking=True
    )
    assert appliances.client.set_property.await_count == 2
    assert hass.states.get("binary_sensor.oven_kitchen_timer_1_complete").state == "off"


@oven_only
async def test_answered_resend_confirms_after_the_push_wait(hass, appliances, monkeypatch):
    monkeypatch.setattr("custom_components.subzero.coordinator.CONTROL_PUSH_TIMEOUT", 5)
    data = {"entity_id": "number.oven_kitchen_timer_1_duration", "value": 15}
    await hass.services.async_call("number", "set_value", data, blocking=True)
    appliances.behavior["push"] = False
    original = appliances.client.set_property.side_effect

    async def write(device_id, key, value):
        # The first restart request goes unanswered and the next is slow.
        if appliances.client.set_property.await_count == 2:
            await asyncio.Event().wait()
        await asyncio.sleep(0.03)
        await original(device_id, key, value)

    appliances.client.set_property.side_effect = write
    await hass.services.async_call("number", "set_value", data, blocking=True)
    assert appliances.client.set_property.await_count == 3


@oven_only
async def test_unanswered_start_resend_stops_the_start(hass, appliances):
    await appliances.update(
        "oven",
        {"appliance_type": "17.15.1.3", "cav_remote_ready": True, "cav_cook_mode": 1},
    )
    original = appliances.client.set_property.side_effect

    async def write(device_id, key, value):
        if key == "cav_cook_mode":
            await hang(device_id, key, value)
        await original(device_id, key, value)

    appliances.client.set_property.side_effect = write
    with pytest.raises(HomeAssistantError, match="did not confirm"):
        await hass.services.async_call(
            "button", "press", {"entity_id": "button.oven_start_upper_oven"}, blocking=True
        )
    assert appliances.client.set_property.await_args_list == [call("oven", "cav_cook_mode", 1)] * 3


# Without a usable start time, a running timer that ends within about a minute of the
# requested end looks like the requested one.
@oven_only
@pytest.mark.parametrize("previous_minutes", [17, 45])
async def test_timer_ack_without_correct_end_time_is_not_success(
    hass, appliances, previous_minutes
):
    appliances.behavior["accept"] = False
    await appliances.update(
        "oven",
        {
            "kitchen_timer_active": True,
            "kitchen_timer_start_time": dt_util.utcnow().isoformat(),
            "kitchen_timer_end_time": (
                dt_util.utcnow() + timedelta(minutes=previous_minutes)
            ).isoformat(),
        },
    )
    with pytest.raises(HomeAssistantError, match="did not confirm"):
        await hass.services.async_call(
            "number",
            "set_value",
            {"entity_id": "number.oven_kitchen_timer_1_duration", "value": 15},
            blocking=True,
        )
    assert hass.states.get("number.oven_kitchen_timer_1_duration").state == str(previous_minutes)
    assert appliances.client.set_property.await_count == 3


@oven_only
@pytest.mark.parametrize(("complete", "clock_ahead"), [(False, 0), (True, 0), (True, 10)])
async def test_a_timer_that_just_finished_does_not_confirm_a_one_minute_timer(
    hass, appliances, complete, clock_ahead
):
    await appliances.update(
        "oven",
        {
            "kitchen_timer_active": True,
            "kitchen_timer_complete": complete,
            "kitchen_timer_end_time": (
                dt_util.utcnow() + timedelta(seconds=clock_ahead - 1)
            ).isoformat(),
        },
    )
    # The cloud acknowledges the write, but the oven ignores it.
    appliances.behavior["accept"] = False
    data = {"entity_id": "number.oven_kitchen_timer_1_duration", "value": 1}
    with pytest.raises(HomeAssistantError, match="did not confirm"):
        await hass.services.async_call("number", "set_value", data, blocking=True)
    appliances.behavior["accept"] = True
    await hass.services.async_call("number", "set_value", data, blocking=True)
    assert hass.states.get("binary_sensor.oven_kitchen_timer_1_complete").state == "off"


@oven_only
@pytest.mark.parametrize("push", [True, False])
async def test_timer_restarts_are_confirmed(hass, appliances, push):
    appliances.behavior["push"] = push
    entity_id = "number.oven_kitchen_timer_1_duration"
    for minutes in (15, 15, 30):
        await hass.services.async_call(
            "number", "set_value", {"entity_id": entity_id, "value": minutes}, blocking=True
        )
        assert hass.states.get(entity_id).state == str(minutes)
        # The next write restarts a timer that has been running for a while.
        started = dt_util.utcnow() - timedelta(minutes=10)
        await appliances.update(
            "oven",
            {
                "kitchen_timer_start_time": started.isoformat(),
                "kitchen_timer_end_time": (started + timedelta(minutes=minutes)).isoformat(),
            },
        )
    assert appliances.client.set_property.await_count == 3


@oven_only
@pytest.mark.parametrize("outcome", ["restarted", "unchanged", "stopped"])
async def test_unrelated_update_does_not_confirm_a_timer_restart(hass, appliances, outcome):
    entity_id = "number.oven_kitchen_timer_1_duration"
    data = {"entity_id": entity_id, "value": 15}
    await hass.services.async_call("number", "set_value", data, blocking=True)
    original = appliances.client.set_property.side_effect
    appliances.client.state.reset_mock()

    async def write(device_id, key, value):
        if outcome == "restarted":
            await original(device_id, key, value)
            return
        if outcome == "stopped":
            appliances.states["oven"].update(
                kitchen_timer_active=False,
                kitchen_timer_start_time=None,
                kitchen_timer_end_time=None,
            )
        await appliances.update("oven", {"cav_light_on": True})

    appliances.client.set_property.side_effect = write
    if outcome == "stopped":
        with pytest.raises(HomeAssistantError, match="did not confirm"):
            await hass.services.async_call("number", "set_value", data, blocking=True)
        assert hass.states.get(entity_id).state != "15"
    else:
        await hass.services.async_call("number", "set_value", data, blocking=True)
        assert appliances.client.state.await_count == (outcome == "unchanged")
        assert hass.states.get(entity_id).state == "15"


@oven_only
async def test_timer_end_in_another_format_does_not_confirm_a_restart(hass, freezer, appliances):
    # In the hour that repeats when clocks fall back, Python never finds a local time
    # equal to the same moment in another zone.
    await hass.config.async_set_time_zone("America/Los_Angeles")
    freezer.move_to("2026-11-01T08:00:00+00:00")
    coordinator = appliances.entry.runtime_data.coordinators["oven"]
    await appliances.update(
        "oven", {"kitchen_timer_active": True, "kitchen_timer_end_time": "2026-11-01T01:15:00"}
    )
    appliances.client.state.reset_mock()

    written = asyncio.Event()

    async def write(*_):
        await appliances.update("oven", {"kitchen_timer_end_time": "2026-11-01T08:15:00+00:00"})
        written.set()

    appliances.client.set_property.side_effect = write
    command = asyncio.create_task(coordinator.async_set_properties({"kitchen_timer_duration": 15}))
    await asyncio.wait_for(written.wait(), 1)
    # The write waits out its push confirmation before reading.
    freezer.tick(1)
    await command
    assert appliances.client.state.await_count == 1


@oven_only
@pytest.mark.parametrize("failure", ["rate_limited", "disconnected"])
async def test_failed_read_does_not_confirm_a_timer_restart(hass, appliances, failure):
    coordinator = appliances.entry.runtime_data.coordinators["oven"]
    await coordinator.async_set_properties({"kitchen_timer_duration": 15})
    client = appliances.client
    client.set_property.reset_mock(side_effect=True)

    async def read(device_id):
        if failure == "rate_limited":
            raise RateLimited(300)
        await appliances.updates.put(ApiError("Stream disconnected"))
        await hass.async_block_till_done()
        return {**appliances.states[device_id], "kitchen_timer_active": False}

    client.state.side_effect = read
    with pytest.raises(HomeAssistantError, match="did not confirm"):
        await coordinator.async_set_properties({"kitchen_timer_duration": 15})
    client.set_property.assert_awaited_once_with("oven", "kitchen_timer_duration", 15)


@oven_only
@pytest.mark.parametrize("problem", ["disconnected", "rejected"])
async def test_new_timer_end_confirms_a_restart_without_a_read(hass, appliances, problem):
    data = {"entity_id": "number.oven_kitchen_timer_1_duration", "value": 15}
    await hass.services.async_call("number", "set_value", data, blocking=True)
    client = appliances.client
    original = client.set_property.side_effect
    client.set_property.reset_mock()
    client.state.reset_mock()

    async def write(device_id, key, value):
        await original(device_id, key, value)
        await hass.async_block_till_done()
        if problem == "rejected":
            raise ApiError("Sub-Zero returned HTTP 503.")
        await appliances.updates.put(ApiError("Stream disconnected"))
        await hass.async_block_till_done()

    client.set_property.side_effect = write
    client.state.side_effect = ApiError("Status read failed.")
    await hass.services.async_call("number", "set_value", data, blocking=True)
    client.set_property.assert_awaited_once_with("oven", "kitchen_timer_duration", 15)
    client.state.assert_not_awaited()


@oven_only
async def test_one_read_confirms_a_timer_restart_after_a_disconnect(hass, appliances):
    data = {"entity_id": "number.oven_kitchen_timer_1_duration", "value": 15}
    await hass.services.async_call("number", "set_value", data, blocking=True)
    client = appliances.client
    client.set_property.reset_mock()
    client.state.reset_mock()

    async def write(*_):
        await appliances.updates.put(ApiError("Stream disconnected"))
        await hass.async_block_till_done()

    client.set_property.side_effect = write
    client.state.side_effect = [dict(appliances.states["oven"]), ApiError("Status read failed.")]
    await hass.services.async_call("number", "set_value", data, blocking=True)
    client.set_property.assert_awaited_once_with("oven", "kitchen_timer_duration", 15)
    assert client.state.await_count == 1


@oven_only
async def test_rejected_timer_write_is_not_confirmed_by_a_late_restart(hass, appliances):
    entity_id = "number.oven_kitchen_timer_1_duration"
    started = dt_util.utcnow() - timedelta(minutes=3)
    earlier = {
        "kitchen_timer_active": True,
        "kitchen_timer_start_time": started.isoformat(),
        "kitchen_timer_end_time": (started + timedelta(minutes=15)).isoformat(),
    }

    async def write(device_id, key, value):
        # A timer restarted minutes ago arrives late, and the API rejects this write.
        await appliances.update("oven", earlier)
        raise ApiError("Sub-Zero returned HTTP 503.")

    appliances.client.set_property.side_effect = write
    with pytest.raises(HomeAssistantError, match="did not confirm"):
        await hass.services.async_call(
            "number", "set_value", {"entity_id": entity_id, "value": 15}, blocking=True
        )
    assert appliances.client.set_property.await_count == 3


@oven_only
async def test_timer_times_without_an_offset_follow_the_pushed_clock(hass, appliances):
    # The appliance keeps local time three hours ahead of Home Assistant's time zone.
    zone = timezone(dt_util.now().utcoffset() + timedelta(hours=3))
    appliances.behavior["zone"] = zone
    entity_id = "number.oven_kitchen_timer_1_duration"
    # Until a push reports the appliance clock, they read as Home Assistant's local time.
    with pytest.raises(HomeAssistantError, match="did not confirm"):
        await hass.services.async_call(
            "number", "set_value", {"entity_id": entity_id, "value": 15}, blocking=True
        )
    await appliances.update("oven", {"time": dt_util.now(zone).isoformat()})
    # Status reads report the clock in UTC, which does not replace the pushed zone.
    appliances.states["oven"]["time"] = dt_util.utcnow().isoformat()
    await appliances.entry.runtime_data.coordinators["oven"].async_refresh()
    await hass.services.async_call(
        "number", "set_value", {"entity_id": entity_id, "value": 20}, blocking=True
    )
    assert hass.states.get(entity_id).state == "20"
    assert appliances.client.set_property.await_count == 4


@oven_only
@pytest.mark.parametrize(("prefix", "suffix"), [("kitchen_timer", "_1"), ("kitchen_timer2", "_2")])
async def test_running_timer_counts_down_from_its_end(hass, freezer, appliances, prefix, suffix):
    duration = f"number.oven_kitchen_timer{suffix}_duration"

    async def write(device_id, key, value):
        # Ovens report a start decades early or after the end, and a correct end.
        end = dt_util.utcnow() + timedelta(minutes=value)
        await appliances.update(
            "oven",
            {
                f"{prefix}_active": True,
                f"{prefix}_start_time": "2000-01-01T00:00:00",
                f"{prefix}_end_time": end.isoformat(),
            },
        )

    appliances.client.set_property.side_effect = write
    await hass.services.async_call(
        "number", "set_value", {"entity_id": duration, "value": 2}, blocking=True
    )
    assert appliances.client.set_property.await_count == 1
    assert hass.states.get(duration).state == "2"
    for minutes_left in ("1", "0"):
        await advance(hass, freezer, timedelta(minutes=1))
        assert hass.states.get(duration).state == minutes_left
    assert (
        er.async_get(hass).async_get_entity_id("sensor", DOMAIN, f"oven_{prefix}_start_time")
        is None
    )


def test_clock_zone_prefers_home_time_zone_when_offsets_match(hass):
    home = dt_util.get_default_time_zone()
    assert clock_zone(dt_util.now().isoformat()) is home
    assert clock_zone("2026-10-05T15:29:24+05:30") == timezone(timedelta(hours=5, minutes=30))
    # The last would fall before year 1 in Home Assistant's zone.
    for value in ("2026-10-05T15:29:24", "not a time", None, "0001-01-01T00:00:00+00:00"):
        assert clock_zone(value) is None


@pytest.mark.parametrize(
    ("device", "key", "value", "message"),
    [
        ("oven", "kitchen_timer_duration", -1, "timer duration"),
        ("oven", "kitchen_timer2_duration", 720, "timer duration"),
        ("oven", "kitchen_timer_duration", True, "timer duration"),
        ("fridge", "accent_light_level", 101, "appliance option"),
        ("fridge", "accent_light_level", -1, "appliance option"),
        ("dishwasher", "delay_start_timer_duration", 13, "range"),
        ("dishwasher", "delay_start_timer_duration", 0.5, "range"),
        ("dishwasher", "wash_cycle", 0, "dishwasher option"),
        ("dishwasher", "wash_cycle", 13, "dishwasher option"),
        ("dishwasher", "wash_cycle", True, "dishwasher option"),
    ],
)
async def test_invalid_new_control_values_never_reach_cloud(coordinator, key, value, message):
    with pytest.raises(ServiceValidationError, match=message):
        await coordinator.async_set_properties({key: value})
    coordinator.client.set_property.assert_not_called()


@dishwasher_only
@pytest.mark.parametrize("status", [0, 1])
async def test_dishwasher_cycle_selection_does_not_start_a_wash(hass, appliances, status):
    await appliances.update("dishwasher", {"wash_cycle": 0, "wash_status": status})
    entity_id = "select.dishwasher_wash_cycle"
    assert hass.states.get(entity_id).state == "unknown"
    assert "None" not in hass.states.get(entity_id).attributes["options"]
    await hass.services.async_call(
        "select", "select_option", {"entity_id": entity_id, "option": "Heavy"}, blocking=True
    )
    appliances.client.set_property.assert_awaited_once_with("dishwasher", "wash_cycle", 3)
    assert hass.states.get(entity_id).state == "Heavy"
    assert hass.states.get("sensor.dishwasher_wash_cycle").state == "Heavy"
    assert appliances.states["dishwasher"]["wash_cycle_on"] is False


@dishwasher_only
async def test_dishwasher_cycle_change_requires_idle_status(hass, appliances, subtests):
    coordinator = appliances.entry.runtime_data.coordinators["dishwasher"]
    for status in (2, 3, 4, 5, 6, 7, 8, None, True):
        with subtests.test(status=status):
            await appliances.update("dishwasher", {"wash_status": status})
            assert hass.states.get("select.dishwasher_wash_cycle").state == "unavailable"
            with pytest.raises(ServiceValidationError, match="idle or waiting to start"):
                await coordinator.async_set_properties({"wash_cycle": 3})
            await appliances.update("dishwasher", {"wash_status": 0})
            assert hass.states.get("select.dishwasher_wash_cycle").state == "Normal"
    appliances.client.set_property.assert_not_called()


@dishwasher_only
@pytest.mark.parametrize("accept", [True, False])
async def test_dishwasher_cancel_needs_confirmation_but_not_remote_ready(hass, appliances, accept):
    entity_id = "button.dishwasher_cancel_wash_cycle"
    assert hass.states.get(entity_id).state == "unavailable"
    await appliances.update(
        "dishwasher",
        {"wash_cycle_on": True, "wash_status": 2, "remote_ready": False, "door_ajar": True},
    )
    appliances.behavior["accept"] = accept
    if accept:
        await hass.services.async_call("button", "press", {"entity_id": entity_id}, blocking=True)
        assert hass.states.get("binary_sensor.dishwasher_wash_cycle_active").state == "off"
        assert hass.states.get(entity_id).state == "unavailable"
    else:
        with pytest.raises(HomeAssistantError, match="did not confirm"):
            await hass.services.async_call(
                "button", "press", {"entity_id": entity_id}, blocking=True
            )
        assert hass.states.get("binary_sensor.dishwasher_wash_cycle_active").state == "on"
    assert appliances.client.set_property.await_args_list == [
        call("dishwasher", "wash_cycle_on", False)
    ] * (1 if accept else 3)


@dishwasher_only
@pytest.mark.parametrize("confirmation", ["push", "read", "never"])
async def test_delayed_wash_cancel_requires_the_delay_to_end(hass, appliances, confirmation):
    await appliances.update(
        "dishwasher",
        {"wash_cycle_on": False, "wash_status": 7, "delay_start_timer_active": True},
    )

    delay_ends = confirmation != "never"
    reads = appliances.client.state.await_count

    async def cancel(device_id, key, value):
        properties = {
            "wash_cycle_on": False,
            "wash_status": 4 if delay_ends else 7,
            "delay_start_timer_active": not delay_ends,
        }
        appliances.states[device_id].update(properties)
        if confirmation == "read":
            properties = {"wash_cycle_on": False}
        await appliances.updates.put((device_id, StateUpdate(properties, full=False)))

    appliances.client.set_property.side_effect = cancel
    entity_id = "button.dishwasher_cancel_wash_cycle"
    if delay_ends:
        await hass.services.async_call("button", "press", {"entity_id": entity_id}, blocking=True)
    else:
        with pytest.raises(HomeAssistantError, match="did not confirm"):
            await hass.services.async_call(
                "button", "press", {"entity_id": entity_id}, blocking=True
            )
    assert appliances.client.set_property.await_args_list == [
        call("dishwasher", "wash_cycle_on", False)
    ] * (1 if delay_ends else 3)
    await hass.async_block_till_done()
    assert appliances.entry.runtime_data.coordinators["dishwasher"].data[
        "delay_start_timer_active"
    ] == (not delay_ends)
    if confirmation == "read":
        assert appliances.client.state.await_count == reads + 1


@dishwasher_only
@pytest.mark.parametrize("remote_ready", [True, False])
@pytest.mark.parametrize("presses", [1, 2])
async def test_delayed_wash_start_is_confirmed_by_its_delay_and_sent_once(
    hass, appliances, presses, remote_ready
):
    await appliances.update(
        "dishwasher", {"remote_ready": True, "wash_status": 1, "delay_start_timer_duration": 2}
    )
    entity_id = "button.dishwasher_start_wash_cycle"
    assert hass.states.get(entity_id).state != "unavailable"

    async def start(device_id, key, value):
        # The dishwasher waits without reporting the cycle on or its status as delayed.
        properties = {"delay_start_timer_active": True, "remote_ready": remote_ready}
        appliances.states[device_id].update(properties)
        await appliances.updates.put((device_id, StateUpdate(properties, full=False)))

    appliances.client.set_property.side_effect = start
    results = await asyncio.gather(
        *(
            hass.services.async_call("button", "press", {"entity_id": entity_id}, blocking=True)
            for _ in range(presses)
        ),
        return_exceptions=True,
    )
    assert results[0] is None
    for error in results[1:]:
        assert isinstance(error, ServiceValidationError)
        assert str(error) == "The dishwasher is already waiting for a delayed start."
    appliances.client.set_property.assert_awaited_once_with("dishwasher", "wash_cycle_on", True)
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == "unavailable"


@dishwasher_only
async def test_dishwasher_cancel_follows_wash_status(hass, appliances):
    entity_id = "button.dishwasher_cancel_wash_cycle"
    for status in (0, 6):
        await appliances.update("dishwasher", {"wash_cycle_on": False, "wash_status": status})
        assert hass.states.get(entity_id).state == "unavailable"
    await appliances.update("dishwasher", {"wash_cycle_on": False, "wash_status": 7})
    assert hass.states.get(entity_id).state != "unavailable"
    await hass.services.async_call("button", "press", {"entity_id": entity_id}, blocking=True)
    appliances.client.set_property.assert_awaited_once_with("dishwasher", "wash_cycle_on", False)
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == "unavailable"


@dishwasher_only
@pytest.mark.parametrize("status", [5, 7])
async def test_failed_cancel_is_not_confirmed_by_a_cycle_already_off(hass, appliances, status):
    entity_id = "button.dishwasher_cancel_wash_cycle"
    await appliances.update("dishwasher", {"wash_cycle_on": False, "wash_status": status})
    appliances.client.set_property.side_effect = ApiError("Sub-Zero returned HTTP 503.")
    with pytest.raises(HomeAssistantError, match="HTTP 503"):
        await hass.services.async_call("button", "press", {"entity_id": entity_id}, blocking=True)
    assert (
        appliances.client.set_property.await_args_list
        == [call("dishwasher", "wash_cycle_on", False)] * 3
    )
    assert hass.states.get(entity_id).state != "unavailable"


@dishwasher_only
@pytest.mark.parametrize("status", [None, False, 900])
async def test_failed_cancel_with_unusable_status_keeps_cloud_error(appliances, status):
    await appliances.update("dishwasher", {"wash_cycle_on": False, "wash_status": 5})
    # The next full read still reports the cycle off, but no usable wash status.
    state = appliances.states["dishwasher"]
    if status is None:
        state.pop("wash_status")
    else:
        state["wash_status"] = status
    appliances.client.set_property.side_effect = ApiError("Sub-Zero returned HTTP 503.")
    appliances.client.state.reset_mock()
    coordinator = appliances.entry.runtime_data.coordinators["dishwasher"]
    with pytest.raises(HomeAssistantError, match="HTTP 503"):
        await coordinator.async_cancel_wash()
    appliances.client.state.assert_awaited_with("dishwasher")


@dishwasher_only
@pytest.mark.parametrize("status", [2, 5, 7])
async def test_cancel_ack_while_still_cancellable_is_not_success(hass, appliances, status):
    await appliances.update("dishwasher", {"wash_cycle_on": False, "wash_status": status})
    # The cloud acknowledges the write but the appliance does not change state.
    appliances.behavior["accept"] = False
    entity_id = "button.dishwasher_cancel_wash_cycle"
    with pytest.raises(HomeAssistantError, match="did not confirm"):
        await hass.services.async_call("button", "press", {"entity_id": entity_id}, blocking=True)
    assert (
        appliances.client.set_property.await_args_list
        == [call("dishwasher", "wash_cycle_on", False)] * 3
    )
    assert hass.states.get(entity_id).state != "unavailable"


@dishwasher_only
async def test_drying_cancel_confirmed_by_status_read(hass, appliances):
    await appliances.update("dishwasher", {"wash_cycle_on": False, "wash_status": 5})
    appliances.behavior["push"] = False
    appliances.client.state.reset_mock()
    entity_id = "button.dishwasher_cancel_wash_cycle"
    await hass.services.async_call("button", "press", {"entity_id": entity_id}, blocking=True)
    appliances.client.set_property.assert_awaited_once_with("dishwasher", "wash_cycle_on", False)
    appliances.client.state.assert_awaited_once_with("dishwasher")
    assert hass.states.get(entity_id).state == "unavailable"


@dishwasher_only
async def test_drying_cancel_confirmed_by_later_idle_push(hass, appliances, monkeypatch):
    monkeypatch.setattr("custom_components.subzero.coordinator.CONTROL_CONFIRM_TIMEOUT", 8)
    monkeypatch.setattr("custom_components.subzero.coordinator.CONTROL_PUSH_TIMEOUT", 5)
    await appliances.update("dishwasher", {"wash_cycle_on": False, "wash_status": 5})
    appliances.client.state.reset_mock()
    written = asyncio.Event()

    async def cancel(*_):
        written.set()

    appliances.client.set_property.side_effect = cancel
    entity_id = "button.dishwasher_cancel_wash_cycle"
    coordinator = appliances.entry.runtime_data.coordinators["dishwasher"]
    command = asyncio.create_task(coordinator.async_cancel_wash())
    await asyncio.wait_for(written.wait(), 1)
    await hass.async_block_till_done()
    assert not command.done()
    await appliances.update("dishwasher", {"wash_status": 0})
    await command
    appliances.client.set_property.assert_awaited_once_with("dishwasher", "wash_cycle_on", False)
    appliances.client.state.assert_not_awaited()
    assert hass.states.get(entity_id).state == "unavailable"


@dishwasher_only
async def test_queued_cancel_rechecks_the_wash_status(appliances):
    await appliances.update("dishwasher", {"wash_cycle_on": True, "wash_status": 2})
    coordinator = appliances.entry.runtime_data.coordinators["dishwasher"]
    async with coordinator._command_lock:
        task = asyncio.create_task(coordinator.async_cancel_wash())
        await appliances.update("dishwasher", {"wash_cycle_on": False, "wash_status": 6})
    with pytest.raises(ServiceValidationError, match="no wash cycle to cancel"):
        await task
    appliances.client.set_property.assert_not_awaited()


async def test_dishwasher_modes_follow_capability_and_block_start_in_sabbath(hass, appliances):
    entity_id = "select.dishwasher_mode"
    assert hass.states.get(entity_id) is None
    await appliances.update("dishwasher", {"mode": 0, "remote_ready": True})
    for option, value in (("Child lock", 1), ("Sabbath", 2), ("Normal", 0)):
        await hass.services.async_call(
            "select", "select_option", {"entity_id": entity_id, "option": option}, blocking=True
        )
        appliances.client.set_property.assert_awaited_with("dishwasher", "mode", value)
        assert hass.states.get(entity_id).state == option
        if value == 2:
            assert hass.states.get("button.dishwasher_start_wash_cycle").state == "unavailable"
            with pytest.raises(ServiceValidationError, match="Turn off Sabbath mode"):
                await appliances.entry.runtime_data.coordinators["dishwasher"].async_set_properties(
                    {"wash_cycle_on": True}
                )
    assert appliances.client.set_property.await_count == 3
    await appliances.update("oven", {"mode": 0})
    assert hass.states.get("select.oven_mode") is None


@dishwasher_only
@pytest.mark.parametrize(
    ("properties", "value", "message"),
    [
        ({"mode": 0, "wash_status": 2}, 1, "idle"),
        ({"mode": None}, 0, "unknown"),
        ({"mode": 0}, 3, "dishwasher option"),
        ({"mode": 0}, True, "dishwasher option"),
    ],
)
async def test_invalid_dishwasher_mode_changes_do_not_send(coordinator, properties, value, message):
    coordinator.apply_update(StateUpdate(properties, full=False))
    with pytest.raises(ServiceValidationError, match=message):
        await coordinator.async_set_properties({"mode": value})
    coordinator.client.set_property.assert_not_called()


@pytest.mark.parametrize("device", ["oven", "dishwasher"])
async def test_sabbath_status_combines_boolean_and_special_mode(hass, appliances, device):
    entity_id = f"binary_sensor.{device}_sabbath_mode"
    assert hass.states.get(entity_id) is None
    for properties, expected in (
        ({"mode": 2}, "on"),
        ({"mode": 0}, "off"),
        ({"mode": None}, "unknown"),
        ({"sabbath_on": True}, "on"),
        ({"sabbath_on": False, "mode": 3}, "unknown"),
        ({"mode": 2}, "on"),
        ({"mode": True}, "unknown"),
    ):
        await appliances.update(device, properties)
        assert hass.states.get(entity_id).state == expected
    await appliances.update(device, {"appliance_model": "TEST-MODEL"}, full=True)
    assert hass.states.get(entity_id).state == "unavailable"
    appliances.client.set_property.assert_not_awaited()


@dishwasher_only
async def test_dishwasher_delay_start_then_completion_updates(hass, appliances):
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": "select.dishwasher_delay_start", "option": "12 hours"},
        blocking=True,
    )
    appliances.client.set_property.assert_awaited_once_with(
        "dishwasher", "delay_start_timer_duration", 12
    )
    assert hass.states.get("select.dishwasher_delay_start").state == "12 hours"
    await appliances.update(
        "dishwasher",
        {
            "wash_status": 6,
            "wash_cycle_on": False,
            "wash_cycle_end_time": "2026-09-05T17:00:00Z",
            "rinse_aid_low": True,
        },
    )
    assert hass.states.get("sensor.dishwasher_wash_status").state == "Complete"
    assert hass.states.get("sensor.dishwasher_wash_cycle_end").state == "2026-09-05T17:00:00+00:00"
    assert hass.states.get("binary_sensor.dishwasher_rinse_aid_low").state == "on"


@dishwasher_only
async def test_dishwasher_pending_delayed_and_error_states(hass, appliances):
    for code, label in (
        (1, "Start pending"),
        (3, "Restart pending"),
        (4, "Cancel pending"),
        (7, "Delayed"),
        (8, "Error"),
    ):
        await appliances.update("dishwasher", {"wash_status": code})
        assert hass.states.get("sensor.dishwasher_wash_status").state == label


@oven_only
async def test_gourmet_programs_are_discovered_from_reported_recipe_codes(hass, appliances):
    upper = "sensor.oven_upper_oven_gourmet_program"
    lower = "sensor.oven_lower_oven_gourmet_program"
    assert hass.states.get(upper) is None
    assert hass.states.get(lower) is None

    await appliances.update("oven", {"cav_gourmet_recipe": 45, "cav2_gourmet_recipe": 70})
    assert hass.states.get(upper).state == "Baked potato"
    assert hass.states.get(lower).state == "Fresh pizza"

    await appliances.update("oven", {"cav_gourmet_mode_on": False})
    assert hass.states.get(upper).state == "None"
    assert hass.states.get(lower).state == "Fresh pizza"
    await appliances.update("oven", {"cav_gourmet_mode_on": True})
    assert hass.states.get(upper).state == "Baked potato"

    await appliances.update("oven", {"cav_gourmet_recipe": 0, "cav2_gourmet_recipe": 79})
    assert hass.states.get(upper).state == "None"
    assert hass.states.get(lower).state == "Lasagna, 3 racks"
    appliances.client.set_property.assert_not_awaited()

    with pytest.raises(ServiceValidationError, match="does not report this setting"):
        await appliances.entry.runtime_data.coordinators["oven"].async_set_properties(
            {"cav_gourmet_recipe": 70}
        )
    appliances.client.set_property.assert_not_awaited()


@oven_only
async def test_unrecognized_gourmet_recipe_codes_are_unknown(hass, appliances, subtests):
    entity = "sensor.oven_upper_oven_gourmet_program"
    for value in (True, "45", 45.0, None, -1, 80):
        with subtests.test(value=value):
            await appliances.update("oven", {"cav_gourmet_recipe": value})
            assert hass.states.get(entity).state == "unknown"
            await appliances.update("oven", {"cav_gourmet_recipe": 45})
            assert hass.states.get(entity).state == "Baked potato"


@oven_only
async def test_oven_probe_and_timer_warnings_become_binary_sensors(hass, appliances):
    warnings = {
        "cav_probe_within_10deg": (
            "binary_sensor.oven_upper_oven_probe_within_10deg_of_target",
            True,
        ),
        "cav2_probe_within_10deg": (
            "binary_sensor.oven_lower_oven_probe_within_10deg_of_target",
            False,
        ),
        "cav_cook_timer_within_1min": (
            "binary_sensor.oven_upper_oven_cooking_timer_under_one_minute",
            False,
        ),
        "cav2_cook_timer_within_1min": (
            "binary_sensor.oven_lower_oven_cooking_timer_under_one_minute",
            True,
        ),
        "kitchen_timer_within_1min": ("binary_sensor.oven_kitchen_timer_1_under_one_minute", True),
        "kitchen_timer2_within_1min": (
            "binary_sensor.oven_kitchen_timer_2_under_one_minute",
            False,
        ),
    }
    assert all(hass.states.get(entity_id) is None for entity_id, _ in warnings.values())
    await appliances.update("oven", {key: value for key, (_, value) in warnings.items()})
    for entity_id, value in warnings.values():
        assert hass.states.get(entity_id).state == ("on" if value else "off")
    coordinator = appliances.entry.runtime_data.coordinators["oven"]
    assert coordinator.unrecognized_keys.isdisjoint(warnings)


async def test_appliance_without_a_status_keeps_its_device_details(hass, appliances):
    entry = appliances.entry
    registry = dr.async_get(hass)

    def oven():
        device = registry.async_get_device_by_identifier((DOMAIN, "oven"), entry.entry_id)
        return device.manufacturer, device.model

    assert oven() == ("Wolf", "DO30PM")

    def state(device_id):
        if device_id == "oven":
            raise ApiError("Sub-Zero returned HTTP 503.")
        return dict(appliances.states[device_id])

    appliances.client.state.side_effect = state
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done()
    assert not entry.runtime_data.coordinators["oven"].data
    assert oven() == ("Wolf", "DO30PM")


@oven_only
async def test_coordinators_are_named_for_their_appliance(appliances):
    account = appliances.entry.runtime_data
    assert account.coordinators["oven"].name == "subzero Oven"
    assert account.fault_coordinators["oven"].name == "subzero Oven faults"


async def test_unknown_enum_values_do_not_become_known_modes(hass, appliances):
    await appliances.update(
        "dishwasher", {"wash_cycle": True, "wash_status": 900, "delay_start_timer_duration": 13}
    )
    await appliances.update("oven", {"cav_cook_mode": 100})
    assert hass.states.get("sensor.dishwasher_wash_cycle").state == "unknown"
    assert hass.states.get("sensor.dishwasher_wash_status").state == "unknown"
    assert hass.states.get("select.dishwasher_delay_start").state == "unavailable"
    assert hass.states.get("select.oven_upper_oven_cooking_mode").state == "unavailable"


@fridge_only
async def test_naive_timestamps_use_the_pushed_clock_zone(hass, appliances):
    coordinator = appliances.entry.runtime_data.coordinators["fridge"]
    local = datetime(2026, 9, 5, 10, tzinfo=dt_util.get_default_time_zone())
    await appliances.update("fridge", {"max_ice_start_time": "2026-09-05T10:00:00"})
    # Until a push reports the appliance clock, like the app, Home Assistant's time zone.
    assert hass.states.get("sensor.fridge_max_ice_start").state == local.astimezone(UTC).isoformat()
    expected = "2026-09-05T14:00:00+00:00"
    await appliances.update("fridge", {"time": "2026-09-05T11:00:00-04:00"})
    assert hass.states.get("sensor.fridge_max_ice_start").state == expected
    # Status reads report the clock in UTC, which does not replace the pushed zone.
    appliances.states["fridge"]["time"] = "2026-09-05T15:00:00+00:00"
    await coordinator.async_refresh()
    assert hass.states.get("sensor.fridge_max_ice_start").state == expected
    await appliances.update("fridge", {"max_ice_start_time": "2026-09-05T10:00:00+02:00"})
    assert hass.states.get("sensor.fridge_max_ice_start").state == "2026-09-05T08:00:00+00:00"
    await appliances.update("fridge", {"max_ice_start_time": None})
    assert hass.states.get("sensor.fridge_max_ice_start").state == "unknown"


async def device_diagnostics(hass, entry, device_id):
    device = dr.async_get(hass).async_get_device_by_identifier((DOMAIN, device_id), entry.entry_id)
    return await async_get_device_diagnostics(hass, entry, device)


@fridge_only
async def test_times_at_the_edge_of_the_supported_years_are_ignored(hass, appliances):
    await appliances.update("fridge", {"time": "2026-09-05T11:00:00-04:00"})
    # Each would fall before year 1 in Home Assistant's zone or in UTC.
    await appliances.update("fridge", {"time": "0001-01-01T00:00:00+00:00"})
    await appliances.update("fridge", {"max_ice_start_time": "0001-01-01T00:00:00+05:00"})
    assert hass.states.get("sensor.fridge_max_ice_start").state == "unknown"
    result = await device_diagnostics(hass, appliances.entry, "fridge")
    assert result["clock_zone"] == "UTC-04:00"
    await appliances.update("fridge", {"max_ice_start_time": "2026-09-05T10:00:00"})
    assert hass.states.get("sensor.fridge_max_ice_start").state == "2026-09-05T14:00:00+00:00"


async def test_invalid_targets_make_climate_unavailable(hass, appliances, subtests):
    for value in (None, True, "38", float("nan"), float("inf")):
        with subtests.test(value=value):
            await appliances.update("fridge", {"ref_set_temp": value})
            await appliances.update("oven", {"cav_set_temp": value})
            assert hass.states.get("climate.fridge_refrigerator").state == "unavailable"
            assert hass.states.get("climate.oven_upper_oven").state == "unavailable"
            await appliances.update("fridge", {"ref_set_temp": 38})
            await appliances.update("oven", {"cav_set_temp": 350})
            assert hass.states.get("climate.fridge_refrigerator").state == "cool"
            assert hass.states.get("climate.oven_upper_oven").state == "off"
    appliances.client.set_property.assert_not_called()


@fridge_only
async def test_max_ice_keeps_freezer_temperatures_visible_but_blocks_changes(hass, appliances):
    await appliances.update("fridge", {"max_ice_on": True, "frz_display_temp": -2})
    freezer = hass.states.get("climate.fridge_freezer")
    assert freezer.state == "cool"
    assert freezer.attributes["temperature"] == 0
    assert freezer.attributes["current_temperature"] == -2
    assert hass.states.get("number.fridge_freezer_setpoint").state == "unavailable"
    with pytest.raises(ServiceValidationError, match="Turn off Max ice"):
        await hass.services.async_call(
            "climate",
            "set_temperature",
            {"entity_id": freezer.entity_id, "temperature": 1},
            blocking=True,
        )
    appliances.client.set_property.assert_not_awaited()
    await appliances.update("fridge", {"max_ice_on": False})
    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": freezer.entity_id, "temperature": 1},
        blocking=True,
    )
    appliances.client.set_property.assert_awaited_once_with("fridge", "frz_set_temp", 1)


@fridge_only
@pytest.mark.parametrize("value", [None, 1])
async def test_unknown_max_ice_disables_freezer_controls(hass, appliances, value):
    await appliances.update("fridge", {"max_ice_on": value})
    assert hass.states.get("binary_sensor.fridge_max_ice").state == "unknown"
    assert hass.states.get("climate.fridge_freezer").state == "unavailable"
    assert hass.states.get("number.fridge_freezer_setpoint").state == "unavailable"
    assert hass.states.get("climate.fridge_refrigerator").state == "cool"
    await appliances.update("fridge", {"max_ice_on": False})
    assert hass.states.get("climate.fridge_freezer").state == "cool"
    assert hass.states.get("number.fridge_freezer_setpoint").state == "0"


async def test_full_snapshot_marks_missing_controls_unavailable(hass, appliances):
    await appliances.update(
        "oven", {"appliance_model": "SINGLE-OVEN", "cav_light_on": False}, full=True
    )
    for entity_id in (
        "climate.oven_lower_oven",
        "select.oven_lower_oven_cooking_mode",
        "switch.oven_lower_oven_light",
        "button.oven_start_lower_oven",
        "number.oven_kitchen_timer_1_duration",
    ):
        assert hass.states.get(entity_id).state == "unavailable"
    assert hass.states.get("switch.oven_upper_oven_light").state == "off"
    assert hass.states.get("sensor.dishwasher_wash_status").state == "Idle"


@pytest.mark.parametrize("appliances", ["K", None], indirect=True)
async def test_unknown_units_omit_temperature_entities(hass, appliances):
    assert hass.states.get("climate.oven_upper_oven") is None
    assert hass.states.get("climate.fridge_refrigerator") is None
    assert hass.states.get("number.oven_upper_oven_probe_target_temperature") is None
    assert hass.states.get("select.oven_upper_oven_cooking_mode").state == "Bake"
    assert hass.states.get("number.oven_kitchen_timer_1_duration").state == "0"
    assert hass.states.get("switch.dishwasher_heated_dry").state == "off"


@oven_only
@pytest.mark.parametrize("appliances", ["F", "C"], indirect=True)
async def test_climate_writes_convert_celsius_to_fahrenheit(hass, appliances):
    hass.config.units = METRIC_SYSTEM
    await appliances.update("oven", {"cav_unit_on": True})
    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": "climate.oven_upper_oven", "temperature": 200},
        blocking=True,
    )
    appliances.client.set_property.assert_awaited_once_with("oven", "cav_set_temp", 392)


@pytest.mark.parametrize("appliances", ["F", "C"], indirect=True)
@pytest.mark.parametrize("unit_system", [METRIC_SYSTEM])
async def test_temperature_readings_and_limits_follow_home_assistant_units(hass, appliances):
    temperature = hass.states.get("sensor.fridge_refrigerator_display_temperature")
    assert float(temperature.state) == pytest.approx((37 - 32) / 1.8)
    assert temperature.attributes["unit_of_measurement"] == "°C"
    fridge = hass.states.get("climate.fridge_refrigerator")
    assert fridge.attributes["current_temperature"] == pytest.approx(2.8)
    assert fridge.attributes["temperature"] == pytest.approx(3.3)
    freezer = hass.states.get("climate.fridge_freezer")
    assert freezer.attributes["temperature"] == pytest.approx(-17.8)
    await appliances.update("oven", {"cav_unit_on": True})
    oven = hass.states.get("climate.oven_upper_oven")
    assert oven.attributes["current_temperature"] == pytest.approx(23.9)
    assert oven.attributes["temperature"] == pytest.approx(176.7)

    await appliances.update("oven", {"cav_unit_on": True, "cav_cook_mode": 12})
    oven = hass.states.get("climate.oven_upper_oven")
    assert oven.attributes["min_temp"] == pytest.approx(60)
    assert oven.attributes["max_temp"] == pytest.approx(93.3)
    await hass.services.async_call(
        "climate",
        "set_temperature",
        {"entity_id": oven.entity_id, "temperature": 60},
        blocking=True,
    )
    appliances.client.set_property.assert_awaited_once_with("oven", "cav_set_temp", 140)
    with pytest.raises(ServiceValidationError):
        await hass.services.async_call(
            "climate",
            "set_temperature",
            {"entity_id": oven.entity_id, "temperature": 94},
            blocking=True,
        )
    assert appliances.client.set_property.await_count == 1


async def test_diagnostics_omit_private_values(hass, appliances):
    client = appliances.entry.runtime_data.client
    failure = {"time": "2026-11-15T06:26:14+00:00", "error": "ConnectionLimitReached"}
    client.failed_connections = [failure]
    client.disconnects = [failure]
    client.rate_limits = [{"server": "sznacasigprod.service.signalr.net", "service_full": True}]
    result = await async_get_config_entry_diagnostics(hass, appliances.entry)
    assert result["failed_connections"] == [failure]
    assert result["disconnects"] == [failure]
    assert result["rate_limits"] == [
        {"server": "sznacasigprod.service.signalr.net", "service_full": True}
    ]
    assert result["notifications"]["received"] == 0
    appliances.entry.runtime_data.client.notification_stats["received"] = 3
    assert result["notifications"]["received"] == 0
    encoded = json.dumps(result)
    assert result["push_connected"] is True
    assert "DO30PM" in encoded and "DW2450WS" in encoded
    for private in (
        "192.0.2.1",
        "001122334455",
        "private-network",
        "private-serial",
        "private-registration",
        "test-owner",
        "test-refresh",
        appliances.entry.data["tokens"]["id_token"],
        appliances.entry.data["tokens"]["access_token"],
        "Dishwasher",
    ):
        assert private not in encoded
    appliances.client.state.assert_has_awaits([call("fridge"), call("oven"), call("dishwasher")])
    assert appliances.client.state.await_count == 3


@fridge_only
async def test_diagnostics_list_unrecognized_keys_without_values(hass, appliances):
    coordinator = appliances.entry.runtime_data.coordinators["fridge"]
    appliances.states["fridge"]["new_read_feature"] = {"private_nested_key": "private-read-value"}
    await coordinator.async_refresh()
    await appliances.update("fridge", {"new_push_feature": "private-push-value"})
    await appliances.update(
        "fridge",
        {"appliance_model": "TEST-MODEL", "new_snapshot_feature": "private-snapshot-value"},
        full=True,
    )
    result = await device_diagnostics(hass, appliances.entry, "fridge")
    assert result["unrecognized_state_keys"] == [
        "ap_ssid",
        "new_push_feature",
        "new_read_feature",
        "new_snapshot_feature",
        "remote_svc_reg_token",
    ]
    assert result["state"] == {"appliance_model": "TEST-MODEL"}
    encoded = json.dumps(await async_get_config_entry_diagnostics(hass, appliances.entry))
    for private in (
        "private_nested_key",
        "private-read-value",
        "private-push-value",
        "private-snapshot-value",
    ):
        assert private not in encoded


@oven_only
async def test_every_setup_removes_retired_entities(hass, appliances):
    entry = appliances.entry
    registry = er.async_get(hass)
    light = registry.async_get("switch.oven_upper_oven_light")
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    # Earlier versions created them, and so does a downgrade after this one ran.
    retired = [
        registry.async_get_or_create(domain, DOMAIN, f"oven_{key}", config_entry=entry)
        for domain, key in (
            ("sensor", "kitchen_timer_start_time"),
            ("sensor", "kitchen_timer2_start_time"),
            ("fan", "fan_on"),
            ("light", "light_on"),
            ("switch", "halo_max_percent"),
            ("switch", "delay_enabled"),
            ("switch", "key_tone_on"),
            ("switch", "user_lock_on"),
            ("number", "delay_off_duration"),
            ("select", "auto_sensivity"),
            ("sensor", "filter_count"),
            ("sensor", "filter_max_count"),
        )
    ]
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    for entity in retired:
        assert registry.async_get(entity.entity_id) is None
    assert entry.minor_version == 3
    assert registry.async_get(light.entity_id).id == light.id
    assert hass.states.get(light.entity_id).state == "off"
    appliances.client.set_property.assert_not_called()


async def test_minor_upgrade_removes_only_retired_entities(hass, appliances):
    entry = appliances.entry
    await appliances.update("fridge", {"air_filter_on": True})
    registry = er.async_get(hass)
    switches = [
        entity
        for entity in er.async_entries_for_config_entry(registry, entry.entry_id)
        if entity.domain == "switch"
    ]
    assert len(switches) == 8
    mode = registry.async_get("binary_sensor.fridge_max_ice")
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    switches[0] = registry.async_update_entity(
        switches[0].entity_id, new_entity_id="switch.custom_control"
    )
    switches[1] = registry.async_update_entity(
        switches[1].entity_id, disabled_by=er.RegistryEntryDisabler.USER
    )
    retired = [
        registry.async_get_or_create(
            "binary_sensor",
            DOMAIN,
            switch.unique_id,
            config_entry=entry,
            device_id=switch.device_id,
            suggested_object_id=f"old_{index}",
        )
        for index, switch in enumerate(switches)
    ]
    retired.append(
        registry.async_get_or_create(
            "sensor",
            DOMAIN,
            "fridge_connection_mode",
            config_entry=entry,
            suggested_object_id="custom_connection_mode",
        )
    )
    hass.config_entries.async_update_entry(entry, minor_version=1)
    events = async_capture_events(hass, er.EVENT_ENTITY_REGISTRY_UPDATED)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert entry.minor_version == 3
    removed = {event.data["entity_id"] for event in events if event.data["action"] == "remove"}
    assert removed == {entity.entity_id for entity in retired}
    for entity in retired:
        assert registry.async_get(entity.entity_id) is None
        assert hass.states.get(entity.entity_id) is None
    for switch in switches:
        current = registry.async_get(switch.entity_id)
        assert current.id == switch.id
        assert current.disabled_by is switch.disabled_by
    assert registry.async_get(mode.entity_id).id == mode.id
    assert hass.states.get(mode.entity_id).state == "off"


@fridge_only
@pytest.mark.parametrize("minor_version", [1, 2])
@pytest.mark.parametrize(
    "disabled_by",
    [None, er.RegistryEntryDisabler.INTEGRATION, er.RegistryEntryDisabler.USER],
)
async def test_upgrade_retires_only_accent_light_number(
    hass, appliances, minor_version, disabled_by
):
    entry = appliances.entry
    registry = er.async_get(hass)
    light = registry.async_get("select.fridge_accent_light")
    setpoint = registry.async_get("number.fridge_refrigerator_setpoint")
    await hass.config_entries.async_unload(entry.entry_id)
    await hass.async_block_till_done()
    light = registry.async_update_entity(
        light.entity_id,
        new_entity_id="select.custom_accent_light",
        disabled_by=er.RegistryEntryDisabler.USER,
    )
    retired = registry.async_get_or_create(
        "number",
        DOMAIN,
        light.unique_id,
        config_entry=entry,
        device_id=light.device_id,
        suggested_object_id="custom_accent_light",
        disabled_by=disabled_by,
    )
    hass.config_entries.async_update_entry(entry, minor_version=minor_version)
    events = async_capture_events(hass, er.EVENT_ENTITY_REGISTRY_UPDATED)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    assert [event.data["entity_id"] for event in events if event.data["action"] == "remove"] == [
        retired.entity_id
    ]
    assert registry.async_get(retired.entity_id) is None
    assert hass.states.get(retired.entity_id) is None
    assert entry.minor_version == 3
    current = registry.async_get(light.entity_id)
    assert current.id == light.id
    assert current.disabled_by is er.RegistryEntryDisabler.USER
    assert registry.async_get(setpoint.entity_id).id == setpoint.id
    assert hass.states.get(setpoint.entity_id).state == "38"
    appliances.client.set_property.assert_not_called()


@fridge_only
@pytest.mark.parametrize(
    ("type_id", "high"),
    [(None, 130), ("17.11.2.3", 130), ("17.1.1.1", 70), ("17.5.1.1", 70), ("7.1.1", 70)],
)
async def test_accent_light_uses_reported_series(hass, appliances, type_id, high):
    await appliances.update("fridge", {"appliance_type": type_id})
    entity_id = "select.fridge_accent_light"
    assert hass.states.get(entity_id).attributes["options"] == [
        "Off",
        "On",
        "Low",
        "Medium",
        "High",
    ]
    for option, value in (("High", high), ("On", 100)):
        await hass.services.async_call(
            "select", "select_option", {"entity_id": entity_id, "option": option}, blocking=True
        )
        appliances.client.set_property.assert_awaited_with("fridge", "accent_light_level", value)
        assert hass.states.get(entity_id).state == option


@fridge_only
async def test_accent_light_accepts_both_reported_encodings(hass, appliances):
    await appliances.update("fridge", {"appliance_type": "17.1.1.1", "accent_light_level": 30})
    assert hass.states.get("select.fridge_accent_light").state == "Low"

    async def write(device_id, key, value):
        assert (device_id, key, value) == ("fridge", "accent_light_level", 50)
        await appliances.updates.put(("fridge", StateUpdate({key: 120}, full=False)))

    appliances.client.set_property.side_effect = write
    await hass.services.async_call(
        "select",
        "select_option",
        {"entity_id": "select.fridge_accent_light", "option": "Medium"},
        blocking=True,
    )
    assert hass.states.get("select.fridge_accent_light").state == "Medium"


async def test_live_reporting_mode_updates_during_transport_grace(
    hass, loaded, freezer, monkeypatch
):
    entry, client, updates, _, _ = loaded
    monkeypatch.setattr("custom_components.subzero.coordinator.random.uniform", lambda *_: 0)
    entity_id = "sensor.kitchen_live_reporting_mode"
    er.async_get(hass).async_update_entity(entity_id, disabled_by=None)
    await hass.async_block_till_done()
    await advance(hass, freezer, RELOAD_AFTER_UPDATE_DELAY + 1)
    assert hass.states.get(entity_id).state == "Cloud push"

    await updates.put(ApiError("Stream disconnected"))
    await hass.async_block_till_done()
    assert not client.push_connected
    assert entry.runtime_data.coordinators["test-fridge"].last_update_success
    assert hass.states.get("sensor.kitchen_refrigerator_setpoint").state == "38"
    assert hass.states.get(entity_id).state == "Disconnected"

    client.state.side_effect = ApiError("Status unavailable")
    await advance(hass, freezer, 31)
    assert client.push_connected
    await updates.put(StateUpdate({"ref_set_temp": 39}, full=False))
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == "Cloud push"

    await updates.put(ApiError("Stream disconnected again"))
    await hass.async_block_till_done()
    assert not client.push_connected
    assert entry.runtime_data.coordinators["test-fridge"].last_update_success
    assert hass.states.get("sensor.kitchen_refrigerator_setpoint").state == "39"
    assert hass.states.get(entity_id).state == "Disconnected"


@fridge_only
async def test_uptime_sensor_reports_seconds(appliances):
    coordinator = appliances.entry.runtime_data.coordinators["fridge"]
    uptime = SubZeroSensor(coordinator, next(d for d in SENSOR_DESCRIPTIONS if d.key == "uptime"))
    assert uptime.native_value == 435 * 3600 + 53 * 60 + 58


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("99:59:47", 99 * 3600 + 59 * 60 + 47),
        ("435:53:58", 435 * 3600 + 53 * 60 + 58),
        # Appliances cut uptime to eight characters, dropping its last digits.
        ("387:52:1", 387 * 3600 + 52 * 60 + 10),
        ("1000:00:", 1000 * 3600),
        ("10000:05", 10000 * 3600 + 5 * 60),
        ("1:2:3", 3723),
        ("0:15:30", 930),
        ("12:60:00", None),
        ("12:00:60", None),
        ("-1:00:00", None),
        ("12:00", None),
        ("12345678", None),
        ("", None),
    ],
)
def test_uptime_reads_values_cut_to_eight_characters(value, expected):
    assert uptime_seconds(value) == expected


@fridge_only
async def test_diagnostics_count_push_updates(hass, appliances):
    initial = {
        "snapshots": 0,
        "updates": 0,
        "snapshot_flips": 0,
        "last_snapshot_flip_age_seconds": None,
        "last_received": None,
        "last_channel_message": None,
        "channel_errors": [],
    }
    before = await device_diagnostics(hass, appliances.entry, "fridge")
    assert before["push"] == initial
    appliances.client.last_messages["fridge"] = "2026-10-04T12:00:00+00:00"
    failure = {
        "time": "2026-10-04T12:00:00+00:00",
        "error": "RateLimited",
        "message": "Sub-Zero temporarily limited requests.",
        "reopen": False,
    }
    appliances.client.channel_errors["fridge"] = [failure]
    await appliances.update("fridge", {"ref_door_ajar": True})
    await appliances.update("fridge", {"appliance_model": "TEST-MODEL"}, full=True)
    result = await device_diagnostics(hass, appliances.entry, "fridge")
    assert result["push"]["snapshots"] == 1
    assert result["push"]["updates"] == 1
    assert dt_util.parse_datetime(result["push"]["last_received"]) <= dt_util.utcnow()
    assert result["push"]["last_channel_message"] == "2026-10-04T12:00:00+00:00"
    assert result["push"]["channel_errors"] == [failure]
    assert before["push"] == initial


async def test_device_diagnostics_select_only_the_requested_appliance(hass, appliances):
    result = await device_diagnostics(hass, appliances.entry, "oven")
    assert result["state"]["appliance_model"] == "DO30PM"
    assert "DW2450WS" not in json.dumps(result)
    assert appliances.client.state.await_count == 3


@fridge_only
@pytest.mark.parametrize("code", [105, 217, 305, 400])
async def test_active_faults_refresh_once_for_new_alerts(hass, freezer, appliances, code):
    faults = appliances.client.appliance_faults
    faults.reset_mock()
    timestamp = dt_util.utcnow().isoformat()
    faults.return_value = [ApplianceFault("TEST", 1, True, timestamp, None)]
    alert = {"notif_type": code, "notif_seq": 1, "timestamp": timestamp}
    await appliances.update("fridge", {"notifs": [alert, {**alert, "notif_seq": 2}]})
    await advance(hass, freezer, 10)
    faults.assert_awaited_once_with("fridge")
    assert hass.states.get("sensor.fridge_active_faults").state == "1"

    await appliances.update("fridge", {"notifs": [alert, {**alert, "notif_type": 101}]})
    await advance(hass, freezer, 10)
    faults.assert_awaited_once_with("fridge")


@dishwasher_only
@pytest.mark.parametrize("disable_polling", [False, True])
async def test_service_required_changes_refresh_faults(hass, freezer, appliances, disable_polling):
    faults = appliances.client.appliance_faults
    faults.reset_mock()
    coordinator = appliances.entry.runtime_data.coordinators["dishwasher"]
    await appliances.update("dishwasher", {"service_required": True})
    if disable_polling:
        hass.config_entries.async_update_entry(appliances.entry, pref_disable_polling=True)
    for required, reads in ((True, 1), (False, 2), (False, 2)):
        appliances.states["dishwasher"]["service_required"] = required
        await coordinator.async_read_status()
        await advance(hass, freezer, 10)
        assert faults.await_args_list == ([] if disable_polling else [call("dishwasher")] * reads)


@dishwasher_only
@pytest.mark.parametrize("change", ["alert", "service_required"])
async def test_fault_changes_during_a_slow_refresh_are_read_again(
    hass, freezer, appliances, change
):
    faults = appliances.client.appliance_faults
    faults.reset_mock()
    faults.return_value = [ApplianceFault("DRAIN", 3, True, dt_util.utcnow().isoformat(), None)]
    looking_up, release = asyncio.Event(), asyncio.Event()

    async def metadata(code, series):
        looking_up.set()
        await release.wait()

    appliances.client.fault_metadata.side_effect = metadata
    coordinator = appliances.entry.runtime_data.coordinators["dishwasher"]
    appliances.states["dishwasher"]["service_required"] = True
    await coordinator.async_read_status()
    freezer.tick(3)
    async_fire_time_changed(hass, dt_util.utcnow())
    await looking_up.wait()
    faults.return_value = []
    if change == "alert":
        coordinator.async_receive_event(dt_util.utcnow(), 1, 400)
    else:
        appliances.states["dishwasher"]["service_required"] = False
        await coordinator.async_read_status()
    freezer.tick(3)
    async_fire_time_changed(hass, dt_util.utcnow())
    release.set()
    await hass.async_block_till_done()
    assert faults.await_count == 2
    assert hass.states.get("sensor.dishwasher_active_faults").state == "0"

    await advance(hass, freezer, 10)
    assert faults.await_count == 2


@fridge_only
async def test_active_faults_sensor_counts_active_records_and_caches_metadata(hass, appliances):
    created = "2026-03-01T12:00:00+00:00"
    await appliances.update("fridge", {"appliance_type": "17.15.1.3"})
    appliances.client.appliance_faults = AsyncMock(
        return_value=[
            ApplianceFault("ICE01", 3, True, created, "Ice maker"),
            ApplianceFault("FAN02", 1, False, created, "Fan"),
            ApplianceFault("DOOR03", 4, True, created, None),
        ]
    )
    appliances.client.fault_metadata = AsyncMock(
        side_effect=lambda code, series: {
            "ICE01": {"title": "Ice fault", "resolution_steps": "Reset ice maker"}
        }.get(code, {})
    )
    coordinator = appliances.entry.runtime_data.fault_coordinators["fridge"]
    await coordinator.async_refresh()
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    state = hass.states.get("sensor.fridge_active_faults")
    assert state.state == "2"
    assert state.attributes["faults"] == [
        {
            "code": "ICE01",
            "severity": "high",
            "description": "Ice maker",
            "created": created,
            "title": "Ice fault",
            "resolution_steps": "Reset ice maker",
        },
        {"code": "DOOR03", "severity": "critical", "created": created},
    ]
    assert appliances.client.fault_metadata.await_args_list == [
        call("ICE01", "nge"),
        call("DOOR03", "nge"),
    ]


@fridge_only
@pytest.mark.parametrize(
    "error", [ApiError("Disconnected"), ApiError("Sub-Zero returned HTTP 401.", status=401)]
)
async def test_active_faults_sensor_distinguishes_fetch_failure_from_an_empty_list(
    hass, appliances, error
):
    entity_id = "sensor.fridge_active_faults"
    assert hass.states.get(entity_id).state == "0"
    assert hass.states.get(entity_id).attributes["faults"] == []
    coordinator = appliances.entry.runtime_data.fault_coordinators["fridge"]
    appliances.client.appliance_faults = AsyncMock(side_effect=error)
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == "unavailable"
    assert hass.states.get("sensor.fridge_refrigerator_display_temperature").state == "37"
    assert not hass.config_entries.flow.async_progress_by_handler(DOMAIN)
    appliances.client.appliance_faults = AsyncMock(return_value=[])
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    state = hass.states.get(entity_id)
    assert state.state == "0"
    assert state.attributes["faults"] == []


@fridge_only
async def test_fault_metadata_uses_the_appliance_series_name(hass, appliances):
    created = "2026-03-01T12:00:00+00:00"
    appliances.client.appliance_faults = AsyncMock(
        return_value=[ApplianceFault("ICE01", 3, True, created, None)]
    )
    appliances.client.fault_metadata.reset_mock()
    coordinator = appliances.entry.runtime_data.fault_coordinators["fridge"]
    await coordinator.async_refresh()
    appliances.client.fault_metadata.assert_not_awaited()
    await appliances.update("fridge", {"appliance_type": "17.15.1.3"})
    await coordinator.async_refresh()
    appliances.client.fault_metadata.assert_awaited_once_with("ICE01", "nge")
    appliances.client.fault_metadata.reset_mock()
    await appliances.update("fridge", {"appliance_type": "17.99.1.1"})
    await coordinator.async_refresh()
    appliances.client.fault_metadata.assert_not_awaited()


@fridge_only
async def test_fault_metadata_is_retried_after_a_failed_lookup(hass, appliances):
    created = "2026-03-01T12:00:00+00:00"
    await appliances.update("fridge", {"appliance_type": "17.15.1.3"})
    appliances.client.appliance_faults = AsyncMock(
        return_value=[ApplianceFault("ICE01", 3, True, created, None)]
    )
    appliances.client.fault_metadata = AsyncMock(
        side_effect=[None, {"title": "Ice fault"}, {"title": "should not be used"}]
    )
    coordinator = appliances.entry.runtime_data.fault_coordinators["fridge"]
    await coordinator.async_refresh()
    await coordinator.async_refresh()
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    assert appliances.client.fault_metadata.await_args_list == [
        call("ICE01", "nge"),
        call("ICE01", "nge"),
    ]
    assert hass.states.get("sensor.fridge_active_faults").attributes["faults"] == [
        {"code": "ICE01", "severity": "high", "created": created, "title": "Ice fault"}
    ]


@fridge_only
async def test_diagnostics_include_faults_without_identifiers(hass, appliances):
    created = "2026-03-01T12:00:00+00:00"
    appliances.client.appliance_faults = AsyncMock(
        return_value=[
            ApplianceFault("ICE01", 3, True, created, "Ice maker"),
            ApplianceFault("FAN02", 1, False, created, None),
        ]
    )
    await appliances.entry.runtime_data.fault_coordinators["fridge"].async_refresh()
    result = await device_diagnostics(hass, appliances.entry, "fridge")
    assert result["faults"] == [
        {
            "code": "ICE01",
            "severity": "high",
            "active": True,
            "created": created,
            "description": "Ice maker",
        },
        {"code": "FAN02", "severity": "low", "active": False, "created": created},
    ]
    for item in result["faults"]:
        assert "id" not in item
        assert "deviceId" not in item


@dishwasher_only
@pytest.mark.parametrize("door", [True, 1, None])
async def test_dishwasher_start_requires_a_closed_reported_door(coordinator, door):
    coordinator.apply_update(StateUpdate({"remote_ready": True, "door_ajar": door}, full=False))
    with pytest.raises(ServiceValidationError, match="door"):
        await coordinator.async_set_properties({"wash_cycle_on": True})
    coordinator.client.set_property.assert_not_called()


@oven_only
async def test_timer_complete_is_written_before_timer_active(hass, appliances):
    """Entities write state in registration order, which same-update automations observe."""
    assert await async_setup_component(
        hass,
        "automation",
        {
            "automation": [
                {
                    "trigger": {
                        "platform": "state",
                        "entity_id": "binary_sensor.oven_upper_oven_cooking_timer_active",
                        "to": "off",
                    },
                    "condition": {
                        "condition": "state",
                        "entity_id": "binary_sensor.oven_upper_oven_cooking_timer_complete",
                        "state": "on",
                    },
                    "action": {"event": "timer_done"},
                }
            ]
        },
    )
    events = async_capture_events(hass, "timer_done")
    await appliances.update("oven", {"cav_cook_timer_active": True})
    await appliances.update(
        "oven", {"cav_cook_timer_active": False, "cav_cook_timer_complete": True}
    )
    await hass.async_block_till_done()
    assert len(events) == 1


@fridge_only
async def test_null_setpoint_disables_controls_but_not_the_sensor(hass, appliances):
    await appliances.update("fridge", {"ref_set_temp": None})
    assert hass.states.get("climate.fridge_refrigerator").state == "unavailable"
    assert hass.states.get("number.fridge_refrigerator_setpoint").state == "unavailable"
    assert hass.states.get("sensor.fridge_refrigerator_setpoint").state == "unknown"


@oven_only
@pytest.mark.parametrize(
    ("appliances", "update", "message"),
    [
        (None, {"cav_set_temp": 375}, "temperature unit"),
        ("F", {"cav_cook_mode": 10, "cav_set_temp": 150}, "range"),
    ],
    indirect=["appliances"],
)
async def test_start_rechecks_a_setting_changed_by_an_intervening_push(
    hass, appliances, update, message
):
    await appliances.update("oven", {"appliance_type": "17.15.1.3", "cav_remote_ready": True})
    original_write = appliances.client.set_property.side_effect

    async def write(device_id, key, value):
        await original_write(device_id, key, value)
        if key == "cav_unit_on" and value is True:
            appliances.states[device_id].update(update)
            await appliances.updates.put((device_id, StateUpdate(update, full=False)))

    appliances.client.set_property.side_effect = write
    with pytest.raises(ServiceValidationError, match=message):
        await hass.services.async_call(
            "button", "press", {"entity_id": "button.oven_start_upper_oven"}, blocking=True
        )
    assert [args.args[1] for args in appliances.client.set_property.await_args_list] == [
        "cav_cook_mode",
        "cav_unit_on",
    ]


async def test_climate_steps_by_one_degree_for_refrigeration_and_five_for_ovens(hass, appliances):
    assert hass.states.get("climate.fridge_refrigerator").attributes["target_temp_step"] == 1
    assert hass.states.get("climate.oven_upper_oven").attributes["target_temp_step"] == 5


@pytest.mark.parametrize("unit_system", [METRIC_SYSTEM])
async def test_celsius_setpoints_show_tenths_and_round_to_the_nearest_setpoint(hass, appliances):
    assert hass.states.get("climate.fridge_refrigerator").attributes["target_temp_step"] == 1
    assert hass.states.get("climate.oven_upper_oven").attributes["target_temp_step"] == 5
    entity_id = "number.fridge_refrigerator_setpoint"
    state = hass.states.get(entity_id)
    assert (state.state, state.attributes["step"]) == ("3.3", 1)
    # Sending the shown value back, or repeating one, leaves the setpoint as it is.
    for value in (3.3, 2.5, 2.5):
        await hass.services.async_call(
            "number", "set_value", {"entity_id": entity_id, "value": value}, blocking=True
        )
    appliances.client.set_property.assert_awaited_once_with("fridge", "ref_set_temp", 36)


@fridge_only
async def test_a_celsius_setpoint_number_on_a_fahrenheit_system_shows_tenths(hass, appliances):
    entity_id = "number.fridge_refrigerator_setpoint"
    er.async_get(hass).async_update_entity_options(
        entity_id, "number", {"unit_of_measurement": UnitOfTemperature.CELSIUS}
    )
    await hass.async_block_till_done()
    assert hass.states.get(entity_id).state == "3.3"


@fridge_only
@pytest.mark.parametrize("unit_system", [METRIC_SYSTEM])
async def test_climate_accepts_the_celsius_range_ends_it_shows(hass, appliances):
    fridge = hass.states.get("climate.fridge_refrigerator")
    assert (fridge.attributes["min_temp"], fridge.attributes["max_temp"]) == (1.1, 7.2)
    for value, expected in ((1.1, 34), (7.2, 45)):
        await hass.services.async_call(
            "climate",
            "set_temperature",
            {"entity_id": fridge.entity_id, "temperature": value},
            blocking=True,
        )
        appliances.client.set_property.assert_awaited_with("fridge", "ref_set_temp", expected)


@oven_only
async def test_running_kitchen_timer_without_an_end_time_shows_its_duration(hass, appliances):
    await appliances.update(
        "oven",
        {
            "kitchen_timer_active": True,
            "kitchen_timer_end_time": None,
            "kitchen_timer_duration": 10,
        },
    )
    assert hass.states.get("number.oven_kitchen_timer_1_duration").state == "10"


@oven_only
async def test_kitchen_timer_past_its_end_time_schedules_no_countdown(
    hass, appliances, monkeypatch
):
    track = Mock()
    monkeypatch.setattr("custom_components.subzero.number.async_track_point_in_utc_time", track)
    ended = (dt_util.utcnow() - timedelta(minutes=2)).isoformat()
    await appliances.update("oven", {"kitchen_timer_active": True, "kitchen_timer_end_time": ended})
    assert hass.states.get("number.oven_kitchen_timer_1_duration").state == "0"
    track.assert_not_called()


@pytest.mark.parametrize(
    "cloud_appliance",
    [
        {
            "appliance_model": "DW2450WS",
            "appliance_type": "17.6.1.1",
            "wash_cycle": 2,
            "wash_status": 0,
            "wash_cycle_on": False,
            "door_ajar": False,
        }
    ],
    indirect=True,
)
async def test_dishwasher_that_reports_no_remote_ready_has_no_start_button(hass, cloud_appliance):
    assert hass.states.get("button.kitchen_cancel_wash_cycle") is not None
    assert hass.states.get("button.kitchen_start_wash_cycle") is None


@pytest.mark.parametrize(
    "cloud_appliance",
    [{key: value for key, value in ICE_STATE.items() if not key.startswith("delay_")}],
    indirect=True,
)
async def test_ice_maker_that_reports_no_delay_settings_has_no_delay_buttons(hass, cloud_appliance):
    assert hass.states.get("select.kitchen_ice_maker") is not None
    assert hass.states.get("button.kitchen_end_current_ice_delay") is None
    assert hass.states.get("button.kitchen_cancel_ice_delay_schedule") is None


async def test_offline_appliances_make_their_entities_unavailable(hass, appliances):
    # Ready to start, so the start buttons are available until the appliance is offline.
    await appliances.update("oven", {"cav_remote_ready": True, "cav2_remote_ready": True})
    await appliances.update("dishwasher", {"remote_ready": True})
    registry = er.async_get(hass)
    for unique_id in ("oven_remote_start_cav_unit_on", "dishwasher_remote_start_wash_cycle_on"):
        start = registry.async_get_entity_id("button", DOMAIN, unique_id)
        assert hass.states.get(start).state != "unavailable"
    assert await offline_entities_still_available(hass, appliances.entry) == []


@pytest.mark.parametrize(
    "cloud_appliance",
    [ICE_STATE, DUAL_ZONE_WINE],
    ids=["ice-maker", "wine"],
    indirect=True,
)
async def test_other_offline_appliances_make_their_entities_unavailable(hass, cloud_appliance):
    assert await offline_entities_still_available(hass, cloud_appliance.entry) == []
