"""The energy database on the NAS."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple

import asyncpg

SCHEMA = Path(__file__).with_name("schema.sql")


class Interval(NamedTuple):
    """Energy over one interval of one series."""

    quantity: str
    start: datetime
    seconds: int
    wh_in: float
    wh_out: float | None


class Store:
    """The database, shared by every writer. The password comes from `~/.pgpass`."""

    def __init__(self, pool: asyncpg.Pool[Any]) -> None:
        """Wrap open connections."""
        self._db = pool

    @classmethod
    async def open(cls, host: str = "192.168.1.10") -> Store:
        """Connect, and create the tables where they are missing."""
        db = await asyncpg.create_pool(
            host=host, user="energy", database="energy", timeout=15, min_size=1, max_size=4
        )
        await db.execute(SCHEMA.read_text())
        return cls(db)

    async def close(self) -> None:
        """Disconnect."""
        await self._db.close()

    async def series(
        self,
        source: str,
        device: str,
        described: Iterable[tuple[str, str | None, Sequence[int] | None]],
    ) -> dict[str, int]:
        """Return the id of each `(quantity, name, spaces)`, bringing its name up to date."""
        rows = [
            await self._db.fetchrow(
                """
                INSERT INTO series (source, device, quantity, name, spaces)
                VALUES ($1, $2, $3, $4, $5)
                ON CONFLICT (source, device, quantity)
                DO UPDATE SET name = excluded.name, spaces = excluded.spaces
                RETURNING quantity, id
                """,
                source,
                device,
                quantity,
                name,
                spaces,
            )
            for quantity, name, spaces in described
        ]
        return {row["quantity"]: row["id"] for row in rows}

    async def add_energy(self, ids: dict[str, int], intervals: Sequence[Interval]) -> int:
        """Store intervals once each; return how many were new or had been revised."""
        if not intervals:
            return 0
        done = await self._db.execute(
            """
            INSERT INTO energy (series_id, start, seconds, wh_in, wh_out)
            SELECT * FROM unnest($1::int[], $2::timestamptz[], $3::int[], $4::real[], $5::real[])
            ON CONFLICT (series_id, seconds, start) DO UPDATE
            SET wh_in = excluded.wh_in, wh_out = excluded.wh_out
            WHERE (energy.wh_in, energy.wh_out) IS DISTINCT FROM (excluded.wh_in, excluded.wh_out)
            """,
            [ids[one.quantity] for one in intervals],
            [one.start for one in intervals],
            [one.seconds for one in intervals],
            [one.wh_in for one in intervals],
            [one.wh_out for one in intervals],
        )
        return int(done.split()[-1])
