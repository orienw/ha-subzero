"""Readings and names that follow the Sub-Zero app's own rules."""

import pytest
from homeassistant.exceptions import ServiceValidationError
from homeassistant.helpers import entity_registry as er
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

from custom_components.subzero.controls import ice_mode, ice_mode_properties
from custom_components.subzero.entity import zone_name

CAVITY = {
    "temp": 75,
    "set_temp": 350,
    "unit_on": False,
    "cook_mode": 1,
    "light_on": False,
    "door_ajar": False,
    "remote_ready": True,
    "probe_on": False,
    "probe_temp": 0,
    "probe_set_temp": 0,
    "mode_change_enabled": True,
}
SINGLE_RANGE = {
    "appliance_model": "DF48850SP",
    "appliance_type": "17.8.2.0",
    **{f"cav_{key}": value for key, value in CAVITY.items()},
}
RANGE = {**SINGLE_RANGE, **{f"cav2_{key}": value for key, value in CAVITY.items()}}
SINGLE_WALL_OVEN = {
    "appliance_model": "DO30PM",
    "appliance_type": "1.4.2.3",
    **{f"cav_{key}": value for key, value in CAVITY.items()},
}
DOUBLE_WALL_OVEN = {
    **SINGLE_WALL_OVEN,
    **{f"cav2_{key}": value for key, value in CAVITY.items()},
}
DUAL_ZONE_WINE = {
    "appliance_model": "DEU2450WDZ",
    "appliance_type": "17.14.2.0",
    "wine_set_temp": 40,
    "wine2_set_temp": 55,
    "wine_door_ajar": False,
    "wine_temp_alert_on": False,
}
SINGLE_ZONE_WINE = {
    "appliance_model": "DEU2450W",
    "appliance_type": "17.14.1.0",
    "wine_set_temp": 55,
}


@pytest.fixture(autouse=True)
def fahrenheit(hass):
    hass.config.units = US_CUSTOMARY_SYSTEM


def state(hass, entity_id):
    return hass.states.get(entity_id).state


def friendly_name(hass, entity_id):
    return hass.states.get(entity_id).attributes["friendly_name"]


@pytest.mark.parametrize(
    ("cloud_appliance", "first", "second"),
    [(RANGE, "right", "left"), (DOUBLE_WALL_OVEN, "upper", "lower")],
    indirect=["cloud_appliance"],
    ids=["range", "wall-oven"],
)
async def test_oven_cavity_names_follow_the_appliance(hass, cloud_appliance, first, second):
    for entity_id, name in (
        (f"climate.kitchen_{first}_oven", f"{first.title()} oven"),
        (f"climate.kitchen_{second}_oven", f"{second.title()} oven"),
        (f"sensor.kitchen_{first}_oven_temperature", f"{first.title()} oven temperature"),
        (f"sensor.kitchen_{second}_oven_temperature", f"{second.title()} oven temperature"),
        (f"select.kitchen_{first}_oven_cooking_mode", f"{first.title()} oven cooking mode"),
        (f"switch.kitchen_{second}_oven_light", f"{second.title()} oven light"),
        (f"button.kitchen_start_{first}_oven", f"Start {first} oven"),
        (f"binary_sensor.kitchen_{first}_oven_door", f"{first.title()} oven door"),
        (f"sensor.kitchen_{second}_oven_broil_level", f"{second.title()} oven broil level"),
    ):
        assert friendly_name(hass, entity_id) == f"Kitchen {name}"


@pytest.mark.parametrize(
    ("cloud_appliance", "first", "second"),
    [(SINGLE_RANGE, "right", "left"), (SINGLE_WALL_OVEN, "upper", "lower")],
    indirect=["cloud_appliance"],
)
async def test_a_second_cavity_reported_later_renames_the_first(
    hass, cloud_appliance, first, second
):
    assert friendly_name(hass, "climate.kitchen_oven") == "Kitchen Oven"
    assert friendly_name(hass, "sensor.kitchen_cooking_mode") == "Kitchen Cooking mode"
    # Like the app, the second cavity's setpoint shows that there are two.
    await cloud_appliance.update({"cav2_door_ajar": False})
    assert friendly_name(hass, "climate.kitchen_oven") == "Kitchen Oven"
    await cloud_appliance.update({f"cav2_{key}": value for key, value in CAVITY.items()})
    # Renaming keeps the first cavity's entity IDs.
    for entity_id, name in (
        ("climate.kitchen_oven", f"{first.title()} oven"),
        ("sensor.kitchen_cooking_mode", f"{first.title()} oven cooking mode"),
        ("button.kitchen_start_oven", f"Start {first} oven"),
        (f"climate.kitchen_{second}_oven", f"{second.title()} oven"),
        (f"sensor.kitchen_{second}_oven_cooking_mode", f"{second.title()} oven cooking mode"),
    ):
        assert friendly_name(hass, entity_id) == f"Kitchen {name}"


@pytest.mark.parametrize(
    ("cloud_appliance", "first"),
    [(SINGLE_RANGE, "right"), (SINGLE_WALL_OVEN, "upper")],
    indirect=["cloud_appliance"],
)
async def test_an_upgrade_keeps_first_cavity_entity_ids(hass, cloud_appliance, first):
    # An earlier release created the first cavity's entities without a prefix.
    er.async_get(hass).async_update_entity("switch.kitchen_oven_light", name="Lamp")
    cloud_appliance.state.update({f"cav2_{key}": value for key, value in CAVITY.items()})
    assert await hass.config_entries.async_reload(cloud_appliance.entry.entry_id)
    await hass.async_block_till_done()
    assert friendly_name(hass, "climate.kitchen_oven") == f"Kitchen {first.title()} oven"
    assert friendly_name(hass, "button.kitchen_start_oven") == f"Kitchen Start {first} oven"
    assert hass.states.get(f"climate.kitchen_{first}_oven") is None
    # A user's own name is kept. Home Assistant 2026.11 shows it after the device name.
    assert er.async_get(hass).async_get("switch.kitchen_oven_light").name == "Lamp"


@pytest.mark.parametrize(
    "cloud_appliance",
    [
        {**RANGE, "appliance_model": "IR48751SP", "appliance_type": type_id}
        for type_id in ("17.8.6.1", "17.8.6.2")
    ],
    indirect=True,
)
async def test_48_inch_induction_range_offers_bake_stone_only_on_the_right(hass, cloud_appliance):
    left = hass.states.get("select.kitchen_left_oven_cooking_mode")
    right = hass.states.get("select.kitchen_right_oven_cooking_mode")
    assert "Bake stone" not in left.attributes["options"]
    assert "Bake stone" in right.attributes["options"]
    with pytest.raises(ServiceValidationError, match="supported cooking mode"):
        await cloud_appliance.coordinator.async_set_properties({"cav2_cook_mode": 4})
    cloud_appliance.client.set_property.assert_not_called()


@pytest.mark.parametrize("cloud_appliance", [RANGE], indirect=True)
async def test_a_probe_temperature_of_one_is_no_reading(hass, cloud_appliance):
    entity_id = "sensor.kitchen_right_oven_probe_temperature"
    await cloud_appliance.update({"cav_probe_on": True, "cav_probe_temp": 1})
    assert state(hass, entity_id) == "unknown"
    await cloud_appliance.update({"cav_probe_temp": 120})
    assert state(hass, entity_id) == "120"


@pytest.mark.parametrize("cloud_appliance", [SINGLE_RANGE], indirect=True)
async def test_an_oven_that_is_off_shows_no_temperature(hass, cloud_appliance):
    # Ranges keep reporting their last temperature after turning off.
    assert state(hass, "sensor.kitchen_oven_temperature") == "unknown"
    assert hass.states.get("climate.kitchen_oven").attributes["current_temperature"] is None
    await cloud_appliance.update({"cav_unit_on": True})
    assert state(hass, "sensor.kitchen_oven_temperature") == "75"
    assert hass.states.get("climate.kitchen_oven").attributes["current_temperature"] == 75
    await cloud_appliance.update({"cav_cook_mode": 11, "cav_temp": 600})
    assert state(hass, "sensor.kitchen_oven_temperature") == "600"
    await cloud_appliance.update({"cav_unit_on": False})
    assert state(hass, "sensor.kitchen_oven_temperature") == "unknown"


@pytest.mark.parametrize("cloud_appliance", [SINGLE_RANGE], indirect=True)
async def test_an_oven_climate_shows_whether_it_is_preheating(hass, cloud_appliance):
    def action():
        return hass.states.get("climate.kitchen_oven").attributes.get("hvac_action")

    assert action() == "off"
    # Without the preheat flag, whether it is still heating up is unknown.
    await cloud_appliance.update({"cav_unit_on": True})
    assert action() is None
    await cloud_appliance.update({"cav_at_set_temp": False})
    assert action() == "preheating"
    await cloud_appliance.update({"cav_at_set_temp": True})
    assert action() == "heating"
    await cloud_appliance.update({"cav_unit_on": False})
    assert action() == "off"


@pytest.mark.parametrize(
    "cloud_appliance",
    [{key: value for key, value in SINGLE_RANGE.items() if key != "cav_unit_on"}],
    indirect=True,
)
async def test_an_oven_without_a_power_state_shows_its_temperature(hass, cloud_appliance):
    assert state(hass, "sensor.kitchen_oven_temperature") == "75"


@pytest.mark.parametrize("cloud_appliance", [RANGE], indirect=True)
async def test_broil_level_follows_the_broil_setpoint(hass, cloud_appliance):
    entity_id = "sensor.kitchen_right_oven_broil_level"
    assert state(hass, entity_id) == "unknown"
    await cloud_appliance.update({"cav_unit_on": True, "cav_cook_mode": 3})
    for temperature, level in ((350, "Low"), (400, "Medium"), (499, "Medium"), (500, "High")):
        await cloud_appliance.update({"cav_set_temp": temperature})
        assert state(hass, entity_id) == level
    await cloud_appliance.update({"cav_cook_mode": 1})
    assert state(hass, entity_id) == "unknown"
    assert hass.states.get(entity_id).attributes["options"] == ["Low", "Medium", "High"]


@pytest.mark.parametrize("cloud_appliance", [DUAL_ZONE_WINE], indirect=True)
async def test_two_wine_zones_are_upper_and_lower(hass, cloud_appliance):
    for entity_id, name in (
        ("climate.kitchen_upper_wine", "Upper wine"),
        ("climate.kitchen_lower_wine", "Lower wine"),
        ("sensor.kitchen_upper_wine_setpoint", "Upper wine setpoint"),
        ("number.kitchen_lower_wine_setpoint", "Lower wine setpoint"),
        # One door serves both zones.
        ("binary_sensor.kitchen_wine_storage_door", "Wine storage door"),
        ("binary_sensor.kitchen_wine_temperature_alert", "Wine temperature alert"),
    ):
        assert friendly_name(hass, entity_id) == f"Kitchen {name}"


@pytest.mark.parametrize("cloud_appliance", [SINGLE_ZONE_WINE], indirect=True)
async def test_a_second_wine_zone_reported_later_renames_the_first(hass, cloud_appliance):
    assert friendly_name(hass, "climate.kitchen_wine") == "Kitchen Wine"
    await cloud_appliance.update({"wine2_set_temp": 45})
    assert friendly_name(hass, "climate.kitchen_wine") == "Kitchen Upper wine"
    assert friendly_name(hass, "number.kitchen_wine_setpoint") == "Kitchen Upper wine setpoint"
    assert friendly_name(hass, "climate.kitchen_lower_wine") == "Kitchen Lower wine"
    # A snapshot from a different model replaces the state, dropping the second zone.
    await cloud_appliance.update({**SINGLE_ZONE_WINE, "appliance_model": "DEU2450R"}, full=True)
    assert friendly_name(hass, "climate.kitchen_wine") == "Kitchen Wine"


def test_first_kitchen_timer_is_numbered_only_beside_a_second():
    names = {
        "kitchen_timer_duration": "Kitchen timer duration",
        "dismiss_kitchen_timer": "Dismiss kitchen timer",
    }
    two = {"appliance_type": "17.15.1.3", "kitchen_timer2_active": False}
    assert zone_name(two, "kitchen_timer_duration", names) == "Kitchen timer 1 duration"
    assert zone_name(two, "dismiss_kitchen_timer", names) == "Dismiss kitchen timer 1"
    # The app discards the second timer on some series 3 ovens.
    for one in ({"appliance_type": "17.15.1.3"}, {**two, "appliance_type": "17.3.1.1"}):
        assert zone_name(one, "kitchen_timer_duration", names) is None


def test_ice_mode_is_unknown_when_a_flag_is_not_on_or_off():
    assert ice_mode({"ref_set_temp": 38, "ice_maker_on": True, "max_ice_on": "yes"}) is None


def test_an_ice_mode_the_appliance_does_not_report_is_refused():
    with pytest.raises(ServiceValidationError, match="does not support that ice mode"):
        ice_mode_properties({"ref_set_temp": 38, "ice_maker_on": True}, "Night ice")
