"""Copy the utilities' meters from Home Assistant's statistics into the energy database.

    python tools/energy/import_opower.py

Home Assistant's Opower integration collects them a day or two late and corrects up to
30 days back, so every run reads everything again and stores what is new or was revised.
"""

from __future__ import annotations

import asyncio
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import NamedTuple

import asyncpg
from store import HOST, Interval, Store

SOURCE = "opower"
HOUR = 3600
DAY = 86_400

# Home Assistant calls the gas figure CCF. PG&E's meter counts whole CCF, and what arrives
# is that count times a factor near 1.07 that changes from month to month: therms.
WH_PER_THERM = 29_307.1


class Meter(NamedTuple):
    """One utility meter and the statistics that carry it."""

    device: str
    quantity: str
    into: str
    back: str | None
    wh_per_unit: float


METERS = (
    Meter(
        "SMUD",
        "grid",
        "opower:smud_elec_%_energy_consumption",
        "opower:smud_elec_%_energy_return",
        1000,
    ),
    Meter("PG&E", "gas", "opower:pge_gas_%_energy_consumption", None, WH_PER_THERM),
)

type Sums = Sequence[tuple[float, float]]


def usage(sums: Sums) -> dict[float, tuple[int, float]]:
    """Turn running totals into `{start: (seconds, used)}`.

    A total stands for the time until the next one: an hour where the utility gives
    hours, otherwise a day, which daylight saving makes 23 or 25 hours long.
    """
    out: dict[float, tuple[int, float]] = {}
    before = 0.0
    seconds = HOUR
    for index, (start, total) in enumerate(sums):
        if index + 1 < len(sums):
            seconds = DAY if sums[index + 1][0] - start >= 23 * HOUR else HOUR
        out[start] = (seconds, total - before)
        before = total
    return out


def intervals(meter: Meter, into: Sums, back: Sums) -> list[Interval]:
    """One meter's rows, both directions together."""
    returned: Mapping[float, tuple[int, float]] = usage(back)
    return [
        Interval(
            meter.quantity,
            datetime.fromtimestamp(start, UTC),
            seconds,
            used * meter.wh_per_unit,
            returned.get(start, (seconds, 0.0))[1] * meter.wh_per_unit if meter.back else None,
        )
        for start, (seconds, used) in usage(into).items()
    ]


async def main() -> None:
    """Copy both utilities."""
    home_assistant = await asyncpg.connect(
        host=HOST, user="energy", database="homeassistant", timeout=15
    )
    store = await Store.open()

    async def sums(statistic: str | None) -> Sums:
        rows = await home_assistant.fetch(
            """
            SELECT s.start_ts, s.sum FROM statistics s JOIN statistics_meta m ON m.id = s.metadata_id
            WHERE m.statistic_id LIKE $1 ORDER BY s.start_ts
            """,
            statistic,
        )
        return [(row["start_ts"], row["sum"]) for row in rows]

    try:
        for meter in METERS:
            rows = intervals(meter, await sums(meter.into), await sums(meter.back))
            ids = await store.series(SOURCE, meter.device, [(meter.quantity, None, None)])
            changed = await store.add_energy(ids, rows)
            print(f"{meter.device}: {len(rows)} read, {changed} stored", flush=True)  # noqa: T201
    finally:
        await store.close()
        await home_assistant.close()


if __name__ == "__main__":
    asyncio.run(main())
