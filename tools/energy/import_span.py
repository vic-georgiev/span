"""Copy SPAN's metered history into the energy database.

    python tools/energy/import_span.py [--days N]

Takes minutes and hours, newest first, back to where SPAN has nothing older, or `--days`
back. Running it again stores only what is new or was revised.
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping
from datetime import UTC, datetime
import time

from span_cloud import Bucket, PanelHistory, Resolution, panels
from store import Interval, Store

SOURCE = "span_cloud"
DAY_MS = 86_400_000

# Resolution: interval length in seconds, days asked for at once, and how many empty
# requests in a row mean SPAN has nothing older.
PLANS = {Resolution.MINUTELY: (60, 1, 7), Resolution.HOURLY: (3600, 31, 2)}

# SPAN's house figures, as (into, out of) pairs where it meters both directions.
SITE_FLOWS: dict[str, tuple[str, str | None]] = {
    "grid": ("grid_import", "grid_export"),
    "home": ("home_import", "home_export"),
    "battery": ("battery_import", "battery_export"),
    "solar_to_grid": ("solar_to_grid", None),
    "solar_to_home": ("solar_to_home", None),
    "solar_to_battery": ("solar_to_battery", None),
    "battery_to_home": ("battery_to_home", None),
    "grid_to_home": ("grid_to_home", None),
}

type Fetched = Mapping[str, Iterable[Bucket]]


def intervals(fetched: Fetched, *, seconds: int, now_ms: int) -> list[Interval]:
    """SPAN's kWh buckets as Wh, leaving out the interval still being counted."""
    out = []
    for meter, buckets in fetched.items():
        flows = SITE_FLOWS if meter == "site" else {meter: ("import", "export")}
        for bucket in buckets:
            if bucket.end_ms > now_ms or bucket.end_ms - bucket.start_ms != seconds * 1000:
                continue
            start = datetime.fromtimestamp(bucket.start_ms / 1000, UTC)
            for quantity, (into, back) in flows.items():
                # SPAN leaves out a direction in which nothing flowed.
                if into in bucket.values or back in bucket.values:
                    out.append(
                        Interval(
                            quantity,
                            start,
                            seconds,
                            bucket.values.get(into, 0.0) * 1000,
                            bucket.values.get(back, 0.0) * 1000 if back else None,
                        )
                    )
    return out


async def walk_back(
    fetch: Callable[[int, int], Awaitable[Fetched]],
    *,
    now_ms: int,
    span_days: int,
    empty_limit: int,
    oldest_ms: int = 0,
) -> AsyncIterator[Fetched]:
    """Windows of history from today backwards, until SPAN has nothing older."""
    end = (now_ms // DAY_MS + 1) * DAY_MS
    empty = 0
    while empty < empty_limit and end > oldest_ms:
        start = end - span_days * DAY_MS
        fetched = await fetch(start, end)
        empty = 0 if any(fetched.values()) else empty + 1
        yield fetched
        end = start


async def import_panel(store: Store, panel: PanelHistory, days: int | None) -> None:
    """Copy one panel's minutes and hours."""
    now_ms = int(time.time() * 1000)
    oldest_ms = 0 if days is None else now_ms - days * DAY_MS
    ids = await store.series(
        SOURCE,
        panel.model,
        [(node, *panel.labels.get(node, (None, None))) for node in panel.circuits]
        + [(flow, None, None) for flow in SITE_FLOWS],
    )
    for resolution, (seconds, span_days, empty_limit) in PLANS.items():

        async def fetch(start: int, end: int, resolution: Resolution = resolution) -> Fetched:
            return await asyncio.to_thread(panel.fetch, start, end, resolution)

        seen = changed = 0
        first = None
        async for fetched in walk_back(
            fetch,
            now_ms=now_ms,
            span_days=span_days,
            empty_limit=empty_limit,
            oldest_ms=oldest_ms,
        ):
            rows = intervals(fetched, seconds=seconds, now_ms=now_ms)
            changed += await store.add_energy(ids, rows)
            seen += len(rows)
            first = min((row.start for row in rows), default=first)
        print(  # noqa: T201 - a command-line tool
            f"{panel.model}: {resolution.name.lower()} back to {first:%Y-%m-%d %H:%M} UTC, "
            f"{seen} read, {changed} stored"
            if first
            else f"{panel.model}: no {resolution.name.lower()} history",
            flush=True,
        )


async def main(days: int | None) -> None:
    """Copy every panel on the account."""
    store = await Store.open()
    try:
        async with asyncio.TaskGroup() as group:
            for panel in await asyncio.to_thread(panels):
                group.create_task(import_panel(store, panel, days))
    finally:
        await store.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--days", type=int, help="how far back; default: all SPAN has")
    asyncio.run(main(parser.parse_args().days))
