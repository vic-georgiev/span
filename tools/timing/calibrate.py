# ruff: noqa: T201 - a command-line tool, which answers by printing
"""Test two ways to calibrate local time: `python tools/timing/calibrate.py <capture.jsonl>`.

A short cloud burst gives a panel's delay against SPAN's frame time. The panels' own load
changes give the offset between two meters that see the same load, from local data alone.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from datetime import datetime
from pathlib import Path
import random
from statistics import median
import sys

from analyze import (
    COLORS,
    FED,
    LAG_BIN_S,
    UPSTREAM,
    WINDOW_S,
    Capture,
    Series,
    changes,
    equal_value_lags,
    lag_peak,
    local_delay,
    spread,
)
import numpy as np

Signal = Callable[[np.ndarray], np.ndarray]

BURSTS_S = (5, 10, 30, 60)
TRIALS = 150
GRID_S = 0.05
MAX_LAG_S = 2.5
# Below this the two meters' changes are too unlike to name a lag.
MIN_CORRELATION = 0.6


def burst_delay(cloud: Sequence[Series], local: Sequence[Series], tolerance: float) -> float | None:
    """Return local arrival - frame time from one burst, or None if it does not stand out."""
    lags = [
        lag
        for a, b in zip(cloud, local, strict=True)
        for _, lag in equal_value_lags(a, b, tolerance)
    ]
    peak = lag_peak(lags)
    if peak is None or peak.matches < 5 or peak.matches < 3 * peak.by_chance:
        return None
    return median(lag for lag in lags if abs(lag - peak.lag) <= 1.5 * LAG_BIN_S)


def signal(series: Series) -> Signal:
    """Return the value in force at any time."""
    times = np.array([t for t, _ in series])
    values = np.array([v for _, v in series])
    return lambda at: values[np.maximum(np.searchsorted(times, at, side="right") - 1, 0)]


def change_lag(a: Signal, b: Signal, start: float, length: float) -> tuple[float, float]:
    """Return how far b's one-second changes trail a's, and their correlation there."""
    at = np.arange(start - MAX_LAG_S - 1, start + length + MAX_LAG_S, GRID_S)
    second, reach = round(1 / GRID_S), round(MAX_LAG_S / GRID_S)
    da, db = (s(at)[second:] - s(at)[:-second] for s in (a, b))
    db = db[reach:-reach]
    best = (0.0, 0.0)
    for shift in range(-reach, reach + 1):
        shifted = da[reach - shift : len(da) - reach - shift]
        if shifted.std() and db.std():
            r = float(np.corrcoef(shifted, db)[0, 1])
            best = max(best, (shift * GRID_S, r), key=lambda pair: pair[1])
    return best


def between(series: Series, start: float, end: float) -> Series:
    """Return the samples from start up to end."""
    return [sample for sample in series if start <= sample[0] < end]


def report_bursts(capture: Capture, panel: str, *, circuits: bool) -> None:
    """Cut random bursts from the capture and compare each with the minutes around it."""
    keys = capture.shared(panel, circuits=circuits)
    tolerance = 0.5 * 10**-capture.decimals + 0.001
    cloud = [changes(capture.cloud[k]) for k in keys]
    local = [changes(capture.local[k]) for k in keys]
    lags = np.array(local_delay(capture, panel, circuits=circuits)[0])
    if not len(lags):
        return

    def around(at: float) -> float:
        return float(np.median(lags[np.abs(lags[:, 0] - at) < 90, 1]))

    first, last = lags[0, 0], lags[-1, 0]
    print(f"{panel} {'circuits' if circuits else 'main meter'}")
    rng = random.Random(1)
    for length in BURSTS_S:
        errors, unanswered = [], 0
        for _ in range(TRIALS):
            start = rng.uniform(first, last - length)
            found = burst_delay(
                [between(s, start, start + length) for s in cloud],
                [between(s, start - WINDOW_S, start + length + WINDOW_S) for s in local],
                tolerance,
            )
            if found is None:
                unanswered += 1
            else:
                errors.append(abs(found - around(start + length / 2)) * 1000)
        s = spread(errors)
        if s:
            print(
                f"  {length:3} s burst: error median {s['median']:.1f}  p95 {s['p95']:.1f}  "
                f"max {max(errors):.0f} ms, no answer {unanswered} of {TRIALS}"
            )


def meter_offsets(capture: Capture, length: float) -> dict[str, list[tuple[float, float, float]]]:
    """Return `(start, lag, correlation)` per window for meters that see the same load."""
    upstream = capture.local[UPSTREAM, "lugs:downstream"]
    fed = capture.local[FED, "lugs:upstream"]
    branches = [
        signal(series)
        for (panel, label), series in capture.local.items()
        if panel == FED and label.startswith("circuit:")
    ]
    pairs: dict[str, tuple[Signal, Signal]] = {
        "MAIN 16 main meter after MAIN 40 feed-through": (signal(upstream), signal(fed)),
        "MAIN 16 circuits after MAIN 16 main meter": (
            signal(fed),
            lambda at: np.sum([branch(at) for branch in branches], axis=0),
        ),
    }
    edge = MAX_LAG_S + 2
    starts = np.arange(
        max(upstream[0][0], fed[0][0]) + edge,
        min(upstream[-1][0], fed[-1][0]) - edge - length,
        length,
    )
    return {
        name: [(float(at), *change_lag(a, b, float(at), length)) for at in starts]
        for name, (a, b) in pairs.items()
    }


def chart(capture: Capture, out: Path) -> Path:
    """Draw the offset between the two panels' meters through the capture."""
    import matplotlib as mpl  # noqa: PLC0415 - only the chart needs it

    mpl.use("Agg")
    from matplotlib import pyplot as plt  # noqa: PLC0415

    windows = next(iter(meter_offsets(capture, 30).values()))
    kept = [(datetime.fromtimestamp(at), lag) for at, lag, r in windows if r >= MIN_CORRELATION]
    fig, ax = plt.subplots(figsize=(8, 3))
    ax.scatter([t for t, _ in kept], [lag for _, lag in kept], s=20, color=COLORS[UPSTREAM])
    ax.xaxis.set_major_formatter(mpl.dates.DateFormatter("%H:%M"))
    ax.set_ylim(-1.3, 0.3)
    ax.set_ylabel("seconds")
    ax.set_title("MAIN 16 main meter after MAIN 40 feed-through, local arrival", loc="left")
    ax.spines[["top", "right"]].set_visible(False)
    path = out.with_name(f"{out.stem}-meter-offset.png")
    fig.tight_layout()
    fig.savefig(path, dpi=150)
    plt.close(fig)
    return path


def main() -> int:
    """Report on the capture named on the command line."""
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    path = Path(sys.argv[1])
    capture = Capture.read(path)
    print("Short bursts, against the three minutes around each")
    for panel in (UPSTREAM, FED):
        for circuits in (False, True):
            report_bursts(capture, panel, circuits=circuits)
    print("Offsets from local load changes alone, 30 s windows")
    for name, windows in meter_offsets(capture, 30).items():
        lags = [lag for _, lag, r in windows if r >= MIN_CORRELATION]
        s = spread(lags)
        if s:
            print(
                f"  {name}: median {s['median']:+.2f} s, p5 {s['p5']:+.2f}, p95 {s['p95']:+.2f}, "
                f"usable {len(lags)} of {len(windows)}"
            )
    print(f"Wrote {chart(capture, path)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
