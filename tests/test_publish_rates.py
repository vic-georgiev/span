"""Publish rates: the time between the changes each property arrives with."""

from __future__ import annotations

from types import SimpleNamespace

from custom_components.span_panel.publish_rates import PublishRates, masked_labels

from .adapter_fixtures import schema_one_tree
from .captures_replay import HOMIE_PREFIX, replay


class _Clock:
    def __init__(self) -> None:
        self.now = 100.0

    def __call__(self) -> float:
        return self.now


def test_intervals_are_reported_under_the_masked_label_with_no_real_id() -> None:
    """The upstream lugs' power, arriving every 0.5 s, reads as such and masked."""
    tree = schema_one_tree()
    lugs = next(d for d, topics in tree.items() if topics.get("info/direction") == "UPSTREAM")
    adapter = replay(tree)
    client = SimpleNamespace(adapter=adapter)
    clock = _Clock()
    rates = PublishRates(clock)
    rates.attach(client)

    for watts in ("100.0", "200.0", "300.0"):
        adapter.handle_message(f"{HOMIE_PREFIX}/{lugs}/meter/active-power", watts)
        clock.now += 0.5

    report = rates.report(masked_labels(client))
    row = report["properties"]["masked-lugs-upstream meter/active-power"]
    assert row == {"devices": 1, "changes": 3, "median_s": 0.5, "p10_s": 0.5, "min_s": 0.5}
    assert all(key.startswith("masked-") for key in report["properties"])


def test_circuits_are_pooled_and_a_rebuilt_adapter_is_followed() -> None:
    """Numbered labels pool into one row; a new adapter replaces the old callback."""
    first, second = _Adapter(), _Adapter()
    client = SimpleNamespace(adapter=first)
    clock = _Clock()
    rates = PublishRates(clock)
    rates.attach(client)
    rates.attach(client)  # once per adapter
    assert len(first.callbacks) == 1

    client.adapter = second
    rates.attach(client)
    assert first.callbacks == [] and len(second.callbacks) == 1

    for device in ("c1", "c2"):
        second.send(device, "1")
        clock.now += 1.0
        second.send(device, "2")
    labels = {"c1": "masked-circuit-1", "c2": "masked-circuit-2"}
    row = rates.report(labels)["properties"]["masked-circuit meter/active-power"]
    assert row["devices"] == 2 and row["changes"] == 4 and row["median_s"] == 1.0

    rates.detach()
    assert second.callbacks == []


class _Adapter:
    def __init__(self) -> None:
        self.callbacks: list = []

    def register_property_callback(self, callback):
        self.callbacks.append(callback)
        return lambda: self.callbacks.remove(callback)

    def send(self, device: str, value: str) -> None:
        for callback in list(self.callbacks):
            callback(device, "meter", "active-power", value)
