"""Feedthrough Power is on: the House shows it.

An earlier release registered it off by default. The integration switches its own
choice back on, once, and leaves one the user switched off alone.
"""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.helpers import entity_registry as er
import pytest

from custom_components.span_panel.const import DOMAIN
from custom_components.span_panel.sensor import _enable_feedthrough_power
from custom_components.span_panel.sensor_definitions import PANEL_POWER_SENSORS
from custom_components.span_panel.sensor_panel import SpanPanelPowerSensor

from .factories import SpanPanelSnapshotFactory
from .test_sensor_entities import _make_coordinator


def test_feedthrough_power_is_on_by_default() -> None:
    """New installs create it enabled."""
    description = next(d for d in PANEL_POWER_SENSORS if d.key == "feedthroughPowerW")
    assert description.entity_registry_enabled_default is True


@pytest.mark.parametrize(
    ("disabled_by", "expected"),
    [
        (er.RegistryEntryDisabler.INTEGRATION, None),
        (er.RegistryEntryDisabler.USER, er.RegistryEntryDisabler.USER),
    ],
)
def test_an_integration_disabled_feedthrough_power_is_switched_on(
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

    _enable_feedthrough_power(hass, power)

    assert registry.async_get(entry.entity_id).disabled_by is expected
