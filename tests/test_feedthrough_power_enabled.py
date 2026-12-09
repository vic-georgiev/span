"""Sensors upstream turns off are on here: the feed-through ones and the battery's details.

An earlier release registered them off. The integration switches its own choice
back on, once, and leaves one the user switched off alone.
"""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity import EntityDescription
import pytest

from custom_components.span_panel import sensor_definitions
from custom_components.span_panel.const import DOMAIN
from custom_components.span_panel.sensor import enable_registered_off
from custom_components.span_panel.sensor_definitions import ENABLED_HERE, PANEL_POWER_SENSORS
from custom_components.span_panel.sensor_panel import SpanPanelPowerSensor

from .factories import SpanPanelSnapshotFactory
from .test_sensor_entities import _make_coordinator


def _descriptions() -> list[EntityDescription]:
    found: list[EntityDescription] = []
    for value in vars(sensor_definitions).values():
        items = value if isinstance(value, tuple | list) else (value,)
        found.extend(d for d in items if isinstance(d, EntityDescription))
    return found


def test_every_sensor_enabled_here_exists_and_is_on_by_default() -> None:
    """New installs create them enabled; a misspelt key would enable nothing."""
    by_key = {d.key: d for d in _descriptions() if d.key in ENABLED_HERE}
    assert set(by_key) == ENABLED_HERE
    assert all(d.entity_registry_enabled_default for d in by_key.values())


@pytest.mark.parametrize(
    ("disabled_by", "expected"),
    [
        (er.RegistryEntryDisabler.INTEGRATION, None),
        (er.RegistryEntryDisabler.USER, er.RegistryEntryDisabler.USER),
    ],
)
def test_an_integration_disabled_sensor_is_switched_on(
    hass: HomeAssistant,
    disabled_by: er.RegistryEntryDisabler,
    expected: er.RegistryEntryDisabler | None,
) -> None:
    """The integration's own default is undone; the user's choice is kept."""
    snapshot = SpanPanelSnapshotFactory.create(feedthrough_power_w=1112.7)
    coordinator = _make_coordinator(hass, snapshot)
    power = [SpanPanelPowerSensor(coordinator, d, snapshot) for d in PANEL_POWER_SENSORS]
    feedthrough = next(s for s in power if s.entity_description.key == "feedthroughPowerW")
    assert feedthrough.unique_id is not None

    registry = er.async_get(hass)
    entry = registry.async_get_or_create(
        "sensor", DOMAIN, feedthrough.unique_id, disabled_by=disabled_by
    )

    enable_registered_off(hass, power)

    assert registry.async_get(entry.entity_id).disabled_by is expected
