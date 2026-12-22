"""How the utilities' running totals become intervals."""

from __future__ import annotations

from import_opower import DAY, HOUR, METERS, intervals, usage


def test_days_then_hours() -> None:
    """Daily history hands over to hourly, and a 23-hour day is still a day."""
    sums = [(0, 5.0), (DAY, 9.0), (DAY + 23 * HOUR, 10.0), (DAY + 24 * HOUR, 10.5)]
    assert usage(sums) == {
        0: (DAY, 5.0),
        DAY: (DAY, 4.0),
        DAY + 23 * HOUR: (HOUR, 1.0),
        DAY + 24 * HOUR: (HOUR, 0.5),
    }


def test_the_last_day_of_a_daily_meter_is_a_day() -> None:
    """There is no next total to measure it by."""
    assert usage([(0, 1.0), (DAY, 3.0)])[DAY] == (DAY, 2.0)


def test_units_and_directions() -> None:
    """Electricity has a return; gas has none and arrives in therms."""
    smud, gas = METERS
    assert [
        row[2:] for row in intervals(smud, [(0, 2.0), (HOUR, 3.0)], [(0, 0.0), (HOUR, 0.25)])
    ] == [
        (HOUR, 2000.0, 0.0),
        (HOUR, 1000.0, 250.0),
    ]
    assert [row[2:] for row in intervals(gas, [(0, 1.0), (DAY, 1.0)], [])] == [
        (DAY, 29_307.1, None),
        (DAY, 0.0, None),
    ]
