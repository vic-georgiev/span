"""The import's own rules: what becomes a row, and when to stop looking back."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime

from import_span import DAY_MS, intervals, walk_back
import pytest
from span_cloud import Bucket

MINUTE = 60_000
NOW = 20_000 * DAY_MS + 10 * MINUTE + 1


def bucket(start: int, length: int = MINUTE, **values: float) -> Bucket:
    """One of SPAN's intervals."""
    return Bucket(start_ms=start, end_ms=start + length, values=values)


def test_a_circuit_becomes_watt_hours_in_both_directions() -> None:
    """KWh in, Wh out, stamped with the interval's start in UTC."""
    rows = intervals(
        {"circuit-21": [bucket(0, **{"import": 0.0025, "export": 0.0})]}, seconds=60, now_ms=NOW
    )
    assert [tuple(row) for row in rows] == [
        ("circuit-21", datetime(1970, 1, 1, tzinfo=UTC), 60, 2.5, 0.0)
    ]


def test_the_house_becomes_one_row_per_flow() -> None:
    """Paired directions share a row, and a flow SPAN left out makes none."""
    rows = intervals(
        {"site": [bucket(0, grid_import=0.001, grid_export=0.002, solar_to_home=0.003)]},
        seconds=60,
        now_ms=NOW,
    )
    assert {row.quantity: (row.wh_in, row.wh_out) for row in rows} == {
        "grid": (1.0, 2.0),
        "solar_to_home": (3.0, None),
    }


def test_export_alone_is_kept() -> None:
    """SPAN leaves the import out while the house only exports."""
    rows = intervals({"site": [bucket(0, grid_export=0.002)]}, seconds=60, now_ms=NOW)
    assert [(row.quantity, row.wh_in, row.wh_out) for row in rows] == [("grid", 0.0, 2.0)]


@pytest.mark.parametrize(
    "unfinished",
    [bucket(NOW - MINUTE // 2, **{"import": 1.0}), bucket(0, 30_000, **{"import": 1.0})],
    ids=["still open", "shorter than a minute"],
)
def test_an_unfinished_interval_is_left_out(unfinished: Bucket) -> None:
    """It would be stored too small."""
    assert intervals({"circuit-1": [unfinished]}, seconds=60, now_ms=NOW) == []


def test_looking_back_crosses_a_gap_and_stops_at_the_end() -> None:
    """Days 0-2 and 5 have data; two empty days do not end the walk, three do."""
    asked: list[int] = []

    async def fetch(start: int, end: int) -> dict[str, list[Bucket]]:
        assert end - start == DAY_MS
        ago = (NOW - start) // DAY_MS
        asked.append(ago)
        return {"circuit-1": [bucket(start, **{"import": 1.0})] if ago in (0, 1, 2, 5) else []}

    async def run(**limits: int) -> None:
        async for _ in walk_back(fetch, now_ms=NOW, span_days=1, **limits):
            pass

    asyncio.run(run(empty_limit=3))
    assert asked == list(range(9))

    asked.clear()
    asyncio.run(run(empty_limit=3, oldest_ms=NOW - 2 * DAY_MS))
    assert asked == [0, 1, 2]
