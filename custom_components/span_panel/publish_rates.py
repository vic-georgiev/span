"""How often a panel publishes each property, measured on the wire.

SPAN documents no publish rate (discussion #33, question 1). The library reports
each property's new value to a callback; this counts those arrivals and the time
between them, per property, and reports them in diagnostics under the masked
device labels the device tree uses. A panel does not republish an unchanged
payload, so an interval is the time between changes as the panel sends them.
"""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
import re
import statistics
import time
from typing import Any, TypedDict

from span_panel_api_schema_1.tree_export import placeholder_ids

KEPT_INTERVALS = 200
_NUMBERED = re.compile(r"-\d+$")


@dataclass
class _Property:
    count: int = 0
    last: float | None = None
    intervals: deque[float] = field(default_factory=lambda: deque(maxlen=KEPT_INTERVALS))


class RateRow(TypedDict):
    """One property's arrivals, pooled across the devices of a group."""

    devices: int
    changes: int
    median_s: float | None
    p10_s: float | None
    min_s: float | None


class PublishRates:
    """Arrival times of every property one panel publishes."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        """Start empty; `clock` is monotonic seconds."""
        self._clock = clock
        self._started = clock()
        self._props: dict[tuple[str, str, str], _Property] = {}
        self._adapter: object | None = None
        self._unregister: Callable[[], None] | None = None

    def attach(self, client: object) -> None:
        """Watch the client's current adapter, once per adapter.

        A rebuilt adapter does not keep the old one's callbacks, so this is
        called on every snapshot and acts only when the adapter has changed.
        """
        adapter = getattr(client, "adapter", None)
        if (
            adapter is None
            or adapter is self._adapter
            or not hasattr(adapter, "register_property_callback")
        ):
            return
        self.detach()
        self._adapter = adapter
        self._unregister = adapter.register_property_callback(self._record)

    def detach(self) -> None:
        """Stop watching."""
        if self._unregister is not None:
            self._unregister()
        self._unregister = None
        self._adapter = None

    def _record(self, device_id: str, node_id: str, property_id: str, value: str | None) -> None:
        if value is None:
            return
        now = self._clock()
        prop = self._props.setdefault((device_id, node_id, property_id), _Property())
        if prop.last is not None:
            prop.intervals.append(now - prop.last)
        prop.last = now
        prop.count += 1

    def report(self, labels: Mapping[str, str]) -> dict[str, Any]:
        """Rows keyed `label node/property`; numbered labels (circuits) are pooled.

        `labels` maps a device id to its masked label; a device it lacks is
        `masked-unlabelled`, so no real id leaves.
        """
        groups: dict[str, list[tuple[str, _Property]]] = {}
        for (device_id, node, prop), stats in self._props.items():
            label = _NUMBERED.sub("", labels.get(device_id, "masked-unlabelled"))
            groups.setdefault(f"{label} {node}/{prop}", []).append((device_id, stats))
        rows: dict[str, RateRow] = {}
        for key in sorted(groups):
            members = groups[key]
            pooled = sorted(i for _, s in members for i in s.intervals)
            rows[key] = {
                "devices": len({device_id for device_id, _ in members}),
                "changes": sum(s.count for _, s in members),
                "median_s": _round(statistics.median(pooled)) if pooled else None,
                "p10_s": _round(pooled[len(pooled) // 10]) if pooled else None,
                "min_s": _round(pooled[0]) if pooled else None,
            }
        return {"window_s": _round(self._clock() - self._started), "properties": rows}


def _round(seconds: float) -> float:
    return round(seconds, 3)


def masked_labels(client: object) -> dict[str, str]:
    """Device id to the label the masked device tree gives it, or empty.

    Read through the schema-1 adapter's own tree, the one `masked_tree` masks.
    Empty for any other adapter, which then reports every device unlabelled.
    """
    adapter = getattr(client, "adapter", None)
    controller = getattr(adapter, "_controller", None)
    children = getattr(adapter, "_children", None)
    serial = getattr(adapter, "_serial_number", None)
    if controller is None or children is None or serial is None:
        return {}
    root = controller.get_root(serial)
    return placeholder_ids(root, children()) if root is not None else {}
