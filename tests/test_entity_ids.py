"""Entity unique IDs, which tie users' names, history and automations to an entity."""

from pathlib import Path

import pytest
from homeassistant.helpers import entity_registry as er

from custom_components.subzero.const import BINARY_KEYS, STATE_KEYS, WRITABLE_BOOLEAN_KEYS

# One appliance that reports every property gets every entity. An ice maker's type
# is the only one that also gets the ice maker's own entities.
EVERYTHING = {
    **{key: False if key in BINARY_KEYS | WRITABLE_BOOLEAN_KEYS else 1 for key in STATE_KEYS},
    "appliance_model": "TEST-EVERYTHING",
    "appliance_type": "1.21.1.0",
}


@pytest.mark.parametrize("cloud_appliance", [EVERYTHING], indirect=True)
async def test_released_unique_ids_do_not_change(hass, cloud_appliance):
    """Add new entities to entity_ids.txt; changing or removing a line needs a migration."""
    released = Path(__file__).with_name("entity_ids.txt").read_text().splitlines()
    entities = er.async_entries_for_config_entry(er.async_get(hass), cloud_appliance.entry.entry_id)
    reported = sorted(f"{entity.domain} {entity.unique_id}" for entity in entities)
    assert reported == released
