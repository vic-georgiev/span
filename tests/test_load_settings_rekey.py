"""A linked account's load settings follow their circuit to its new device id.

The always-on switch and PowerUp rank number keep their entity ids and history
across firmware r202645, like every other circuit entity, including where an
earlier release ran on the new firmware and registered a second set.
"""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant.common import MockConfigEntry

from custom_components.span_panel.const import DOMAIN
from custom_components.span_panel.device_id_rekey import async_migrate_device_ids
from custom_components.span_panel.id_builder import LOAD_SETTINGS, build_load_setting_unique_id

from .factories import SpanCircuitSnapshotFactory, SpanPanelSnapshotFactory

SERIAL = "xg-2532-3hge7"
OLD_ID = "circuit-5"
NEW_ID = f"{SERIAL}0123456789abcdef-1-16-5"


async def test_load_settings_keep_their_entity_ids_and_the_newer_rows_give_way(
    hass: HomeAssistant,
) -> None:
    """Each original takes its new unique id; the row an earlier release added under it is removed."""
    entry = MockConfigEntry(domain=DOMAIN, title="Span Panel", unique_id=SERIAL)
    entry.add_to_hass(hass)
    registry = er.async_get(hass)
    originals: dict[str, str] = {}
    newer: dict[str, str] = {}
    for domain, key in LOAD_SETTINGS:
        originals[key] = registry.async_get_or_create(
            domain,
            DOMAIN,
            build_load_setting_unique_id(SERIAL, OLD_ID, key),
            config_entry=entry,
            suggested_object_id=f"kitchen_{key}",
        ).entity_id
        newer[key] = registry.async_get_or_create(
            domain,
            DOMAIN,
            build_load_setting_unique_id(SERIAL, NEW_ID, key),
            config_entry=entry,
            suggested_object_id=f"kitchen_{key}",
        ).entity_id
    circuit = SpanCircuitSnapshotFactory.create(circuit_id=NEW_ID, name="Kitchen", tabs=[9])
    snapshot = SpanPanelSnapshotFactory.create(serial_number=SERIAL, circuits={NEW_ID: circuit})

    await async_migrate_device_ids(hass, entry, snapshot)

    for domain, key in LOAD_SETTINGS:
        row = registry.async_get(originals[key])
        assert row is not None
        assert row.unique_id == build_load_setting_unique_id(SERIAL, NEW_ID, key)
        assert registry.async_get(newer[key]) is None
        assert registry.async_get_entity_id(domain, DOMAIN, row.unique_id) == originals[key]
