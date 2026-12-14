"""Read-only cooktop and zone sensors on Wolf induction ranges."""

import pytest
from homeassistant.exceptions import ServiceValidationError

RANGE_STATE = {
    "appliance_model": "IR36550SP",
    "appliance_type": "17.8.5.0",
    "cav_unit_on": False,
    "cooktop_on": False,
    "cooktop_lock_on": True,
    "cooktop_pan_detected": False,
    **{
        f"hob{zone}_{key}": False
        for zone in range(1, 6)
        for key in ("on", "pan_detected", "heat_detected", "bridge_on")
    },
    **{f"hob{zone}_power_level": 0 for zone in range(1, 6)},
}
pytestmark = pytest.mark.parametrize("cloud_appliance", [RANGE_STATE], indirect=True)


async def test_cooktop_discovery_is_read_only(hass, cloud_appliance):
    assert hass.states.get("binary_sensor.kitchen_cooktop").state == "off"
    assert hass.states.get("binary_sensor.kitchen_cooktop_lock").state == "on"
    assert hass.states.get("binary_sensor.kitchen_cooktop_pan_detected").state == "off"
    for zone in range(1, 6):
        for suffix in ("", "_pan", "_heat", "_bridged"):
            entity_id = f"binary_sensor.kitchen_cooktop_zone_{zone}{suffix}"
            assert hass.states.get(entity_id).state == "off"
        level = hass.states.get(f"sensor.kitchen_cooktop_zone_{zone}_power_level")
        assert level.state == "0"
        assert "unit_of_measurement" not in level.attributes
    assert hass.states.get("binary_sensor.kitchen_cooktop_zone_6") is None
    coordinator = cloud_appliance.coordinator
    assert coordinator.unrecognized_keys.isdisjoint(RANGE_STATE)
    for key, value in (
        ("cooktop_on", True),
        ("cooktop_lock_on", False),
        ("hob1_on", True),
        ("hob1_power_level", 5),
    ):
        with pytest.raises(ServiceValidationError):
            await coordinator.async_set_properties({key: value})
    cloud_appliance.client.set_property.assert_not_called()


async def test_cooktop_zone_state_is_independent_of_heat_and_power_level(hass, cloud_appliance):
    await cloud_appliance.update(
        {
            "cooktop_on": True,
            "cooktop_pan_detected": True,
            "hob2_on": True,
            "hob2_pan_detected": True,
            "hob2_bridge_on": True,
            "hob2_power_level": 8,
        }
    )
    assert hass.states.get("binary_sensor.kitchen_cooktop").state == "on"
    assert hass.states.get("binary_sensor.kitchen_cooktop_pan_detected").state == "on"
    assert hass.states.get("binary_sensor.kitchen_cooktop_zone_2_pan").state == "on"
    assert hass.states.get("binary_sensor.kitchen_cooktop_zone_2_bridged").state == "on"
    assert hass.states.get("binary_sensor.kitchen_cooktop_zone_2").state == "on"
    assert hass.states.get("binary_sensor.kitchen_cooktop_zone_1").state == "off"
    assert hass.states.get("binary_sensor.kitchen_cooking").state == "off"

    await cloud_appliance.update({"hob2_on": False, "hob2_heat_detected": True})
    assert hass.states.get("binary_sensor.kitchen_cooktop_zone_2").state == "off"
    assert hass.states.get("binary_sensor.kitchen_cooktop_zone_2_heat").state == "on"
    assert hass.states.get("sensor.kitchen_cooktop_zone_2_power_level").state == "8"


async def test_cooktop_discovers_each_zone_property_as_reported(hass, cloud_appliance):
    await cloud_appliance.update({"hob7_on": True, "hob7_power_level": 3})
    assert hass.states.get("binary_sensor.kitchen_cooktop_zone_7").state == "on"
    assert hass.states.get("sensor.kitchen_cooktop_zone_7_power_level").state == "3"
    assert hass.states.get("binary_sensor.kitchen_cooktop_zone_7_pan") is None

    await cloud_appliance.update({"hob7_on": 1, "hob7_power_level": True})
    assert hass.states.get("binary_sensor.kitchen_cooktop_zone_7").state == "unknown"
    assert hass.states.get("sensor.kitchen_cooktop_zone_7_power_level").state == "unknown"

    del cloud_appliance.state["hob7_on"]
    await cloud_appliance.coordinator.async_refresh()
    assert hass.states.get("binary_sensor.kitchen_cooktop_zone_7").state == "unavailable"
