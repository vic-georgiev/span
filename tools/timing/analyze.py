# ruff: noqa: T201 - a command-line tool, which answers by printing
"""Report what a timing capture says: `python tools/timing/analyze.py <capture.jsonl>`.

Prints numbers and writes PNG charts beside the capture. It gives no verdicts: those
need the limits of each figure weighed, and belong in the findings document.
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
import itertools
import json
from pathlib import Path
from statistics import linear_regression, median, quantiles
import sys
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from custom_components.span_panel.house import _steady, _steps

Series = list[tuple[float, float]]
Lags = list[tuple[float, float]]  # (when, lag), seconds

POWER = "meter/active-power"
UPSTREAM, FED = "MAIN 40", "MAIN 16"
# How far apart one reading's two times are looked for.
WINDOW_S = 15.0
# Consecutive changes closer than this are one switch seen through a partial sample.
MERGE_S = 3.0
# A longer silence between meter messages starts a new publish cycle.
BURST_GAP_S = 0.2
LAG_BIN_S = 0.1
# A frame's resolution field, and its value on a one-second reading. Other values are
# averages over a minute or longer, labelled with the start of that window.
RESOLUTION, ONE_SECOND = "16.3.3.4", 2


# --- pure functions ------------------------------------------------------------------


def spread(values: Sequence[float]) -> dict[str, float] | None:
    """Return count, median and the 5th, 25th, 75th and 95th percentiles."""
    if len(values) < 2:
        return None
    cuts = quantiles(values, n=20, method="inclusive")
    return {
        "n": len(values),
        "p5": cuts[0],
        "p25": cuts[4],
        "median": median(values),
        "p75": cuts[14],
        "p95": cuts[18],
    }


def held(series: Series) -> Series:
    """Repeat each value just before the next one arrives.

    A panel does not republish an unchanged value, so silence means "the same". Without
    this, `_steps` takes a load that sat still over 5 s for a gap and drops its step.
    """
    out = series[:1]
    for (t0, v0), (t1, v1) in itertools.pairwise(series):
        if t1 - t0 > 0.002:
            out.append((t1 - 0.001, v0))
        out.append((t1, v1))
    return out


@dataclass(frozen=True)
class Step:
    """One load change: when its first sample showed, its size, and that sample's share."""

    at: float
    size: float
    first_share: float


def steps(series: Series) -> list[Step]:
    """Return `house._steps`, with a switch spread over consecutive samples made one step.

    `first_share` under 1 is a sample part-way between the levels, as an average over a
    window that the switch falls in would be.
    """
    merged: list[tuple[float, float, float, float]] = []  # at, last, size, first size
    for at, size in _steps(held(series)):
        if merged:
            start, last, total, first = merged[-1]
            if at - last <= MERGE_S and (size > 0) == (total > 0):
                merged[-1] = (start, at, total + size, first)
                continue
        merged.append((at, at, size, size))
    return [Step(at, total, first / total) for at, _, total, first in merged]


def match_steps(a: Sequence[Step], b: Sequence[Step], window: float = WINDOW_S) -> Lags:
    """Return `(a's time, b's time - a's)` for each step seen on both, unambiguous ones only."""

    def candidates(step: Step, others: Sequence[Step]) -> list[Step]:
        return [o for o in others if abs(o.at - step.at) <= window and _steady(o.size, step.size)]

    pairs = []
    for step in a:
        found = candidates(step, b)
        if len(found) == 1 and len(candidates(found[0], a)) == 1:
            pairs.append((step.at, found[0].at - step.at))
    return pairs


def changes(series: Series) -> Series:
    """Return only the samples whose value differs from the one before."""
    return [now for before, now in itertools.pairwise(series) if now[1] != before[1]]


def equal_value_lags(
    a: Series, b: Series, tolerance: float, window: float = WINDOW_S
) -> list[tuple[float, float]]:
    """Return `(a's time, b's time - a's)` wherever both report the same value in the window.

    Chance matches spread over the window; the same reading on both sides piles up at
    one lag, which `lag_peak` finds.
    """
    times = [t for t, _ in b]
    return [
        (at, b[i][0] - at)
        for at, value in a
        for i in range(bisect_left(times, at - window), bisect_right(times, at + window))
        if abs(b[i][1] - value) <= tolerance
    ]


@dataclass(frozen=True)
class Peak:
    """The most common lag, how many matches are near it, and how many chance would put there."""

    lag: float
    matches: int
    by_chance: float


def lag_peak(lags: Iterable[float], window: float = WINDOW_S) -> Peak | None:
    """Return the lag most matches share, to a tenth of a second."""
    bins = Counter(round(lag / LAG_BIN_S) for lag in lags)
    if not bins:
        return None
    span = range(-round(window / LAG_BIN_S), round(window / LAG_BIN_S) + 1)
    best = max(span, key=lambda i: bins[i - 1] + bins[i] + bins[i + 1])
    matches = sum(bins[i] for i in (best - 1, best, best + 1))
    return Peak(best * LAG_BIN_S, matches, 3 * median(bins[i] for i in span))


@dataclass(frozen=True)
class Burst:
    """One publish cycle: when it began, how long it lasted, and which devices it held."""

    start: float
    duration: float
    messages: int
    devices: frozenset[str]


def bursts(arrivals: Sequence[tuple[float, str]], gap: float = BURST_GAP_S) -> list[Burst]:
    """Split `(time, device)` arrivals wherever nothing arrived for `gap`."""
    groups: list[list[tuple[float, str]]] = []
    for arrival in arrivals:
        if groups and arrival[0] - groups[-1][-1][0] <= gap:
            groups[-1].append(arrival)
        else:
            groups.append([arrival])
    return [
        Burst(g[0][0], g[-1][0] - g[0][0], len(g), frozenset(device for _, device in g))
        for g in groups
    ]


def drift_ms_per_hour(lags: Lags) -> float | None:
    """Return the slope of the lag over the capture."""
    if len({t for t, _ in lags}) < 3:
        return None
    return linear_regression([t for t, _ in lags], [lag for _, lag in lags]).slope * 3.6e6


def clock_offset(ntp: Series, at: float) -> float:
    """Return the Mac's NTP offset at `at`, between the measurements either side."""
    if not ntp:
        return 0.0
    index = bisect_left(ntp, (at, float("-inf")))
    if index == 0 or index == len(ntp):
        return ntp[min(index, len(ntp) - 1)][1]
    (t0, o0), (t1, o1) = ntp[index - 1], ntp[index]
    return o0 + (o1 - o0) * (at - t0) / (t1 - t0)


def one_second(frame: dict[str, Any]) -> bool:
    """Whether a cloud frame carries one-second readings and their time."""
    return bool(frame["epoch_ms"]) and [RESOLUTION, ONE_SECOND] in frame["n"]


# --- a capture, as series ------------------------------------------------------------


class Capture:
    """One capture's records, with receive times corrected to NTP time."""

    def __init__(self, records: Iterable[dict[str, Any]]) -> None:
        """Sort the records into series, keyed `(panel, label)`."""
        records = list(records)
        self.ntp: Series = [
            (r["wall"] / 1e9, r["offset_s"])
            for r in records
            if r["k"] == "ntp" and r["offset_s"] is not None
        ]
        self.local: defaultdict[tuple[str, str], Series] = defaultdict(list)
        self.cloud: defaultdict[tuple[str, str], Series] = defaultdict(list)
        self.meter: defaultdict[str, list[tuple[float, str]]] = defaultdict(list)
        self.repeats: defaultdict[str, Counter[bool]] = defaultdict(Counter)
        self.frames: defaultdict[str, list[dict[str, Any]]] = defaultdict(list)
        self.mqtt5: Counter[str] = Counter()
        self.events: list[str] = []
        self.marks: list[float] = []
        self.decimals = 0  # the finest a local power is published to
        last: dict[tuple[str, str, str], str] = {}
        for r in records:
            wall = r["wall"] / 1e9
            r["at"] = at = wall + clock_offset(self.ntp, wall)
            if r["k"] == "local":
                self._add_local(r, at, last)
            elif r["k"] == "cloud":
                self.frames[r["panel"]].append(r)
                if one_second(r):
                    for label, watts in r["w"].items():
                        self.cloud[r["panel"], label].append((r["epoch_ms"] / 1000, watts))
            elif r["k"] == "mark":
                self.marks.append(at)
            elif r["k"] in ("mqtt", "ha", "cloud_error"):
                what = r.get("states") or f"{r.get('event', 'bad frame')} {r['value']}"
                self.events.append(f"{r['k']} {r.get('panel', '')} {what}")
        for series in self.cloud.values():
            series.sort()

    def _add_local(self, r: dict[str, Any], at: float, last: dict[Any, str]) -> None:
        for name in r.get("mqtt5", {}):
            self.mqtt5[f"{r['panel']} {name}"] += 1
        if r["v"] is None:
            return
        topic = (r["panel"], r["d"], r["p"])
        before = last.get(topic)
        last[topic] = r["v"]
        # A retained value is as old as its last change, so its arrival times nothing.
        if r.get("retain"):
            return
        if before is not None:
            self.repeats[r["panel"]][before == r["v"]] += 1
        if r["p"].startswith("meter/"):
            self.meter[r["panel"]].append((at, r["d"]))
        if r["p"] == POWER:
            # The local API counts a circuit's draw as negative, the cloud as positive.
            self.decimals = max(self.decimals, len(r["v"].partition(".")[2]))
            sign = -1 if r["d"].startswith("circuit:") else 1
            self.local[r["panel"], r["d"]].append((at, sign * float(r["v"])))

    @classmethod
    def read(cls, path: Path) -> Capture:
        """Read a capture file."""
        with path.open() as lines:
            return cls(json.loads(line) for line in lines)

    def shared(self, panel: str, *, circuits: bool) -> list[tuple[str, str]]:
        """Return what one panel reports on both sides: its lugs, or its circuits."""
        return sorted(
            key
            for key in self.local.keys() & self.cloud.keys()
            if key[0] == panel and key[1].startswith("circuit:") == circuits
        )


# --- the report ----------------------------------------------------------------------


def show(name: str, values: Sequence[float], unit: str = "ms", scale: float = 1000) -> None:
    """Print one distribution."""
    s = spread([value * scale for value in values])
    if s is None:
        print(f"  {name}: {len(values)} value(s), too few")
        return
    body = "  ".join(f"{k} {s[k]:.0f}" for k in ("p5", "p25", "median", "p75", "p95"))
    print(f"  {name}: n={s['n']}  {body} {unit}")


def power_frames(capture: Capture, panel: str) -> list[dict[str, Any]]:
    """Return the panel's one-second frames."""
    return [f for f in capture.frames[panel] if one_second(f)]


def report_epoch(capture: Capture, panel: str) -> None:
    """Q1: the frame time against its neighbours, Ably's time and its arrival."""
    frames = power_frames(capture, panel)
    kinds = Counter(f["kind"] for f in capture.frames[panel])
    print(f"  frames: {dict(kinds)}")
    epochs = [f["epoch_ms"] / 1000 for f in frames]
    show("spacing, epoch_millis", [b - a for a, b in itertools.pairwise(epochs)])
    show("spacing, arrival", [b["at"] - a["at"] for a, b in itertools.pairwise(frames)])
    show("epoch_millis - arrival", [f["epoch_ms"] / 1000 - f["at"] for f in frames])
    with_ably = [f for f in frames if f["ably_ms"]]
    show("epoch_millis - Ably", [(f["epoch_ms"] - f["ably_ms"]) / 1000 for f in with_ably])
    phases = Counter(f["epoch_ms"] % 1000 // 100 for f in frames)
    print(f"  epoch_millis within the second, by tenth: {[phases[i] for i in range(10)]}")


def report_numbers(capture: Capture) -> None:
    """Q2: every undecoded number in the frames, so an elapsed or interval field shows."""
    seen: defaultdict[tuple[str, str], list[int]] = defaultdict(list)
    for panel_frames in capture.frames.values():
        for frame in panel_frames:
            for path, value in frame["n"]:
                seen[frame["kind"], path].append(value)
    for (kind, path), values in sorted(seen.items()):
        distinct = len(set(values))
        print(
            f"  {kind} {path}: n={len(values)} distinct={distinct} "
            f"min={min(values)} median={median(values):.0f} max={max(values)}"
        )


def report_bursts(capture: Capture, panel: str) -> None:
    """Q3: the publish cycle."""
    found = bursts(capture.meter[panel])
    circuits = {d for _, d in capture.meter[panel] if d.startswith("circuit:")}
    show("cycle period", [b.start - a.start for a, b in itertools.pairwise(found)])
    show("burst duration", [b.duration for b in found])
    show("messages per burst", [b.messages for b in found], unit="", scale=1)
    shares = [len(b.devices & circuits) for b in found]
    show(f"circuits per burst, of {len(circuits)}", shares, unit="", scale=1)
    repeats = capture.repeats[panel]
    print(f"  republished unchanged: {repeats[True]} of {repeats.total()} messages")


def local_delay(capture: Capture, panel: str, *, circuits: bool) -> tuple[Lags, Lags]:
    """Return local arrival - epoch_millis, from equal values and from matched steps."""
    equal: Lags = []
    stepped: Lags = []
    # The cloud's milliwatts, rounded as the panel publishes them locally.
    tolerance = 0.5 * 10**-capture.decimals + 0.001
    for key in capture.shared(panel, circuits=circuits):
        cloud, local = capture.cloud[key], capture.local[key]
        equal += equal_value_lags(changes(cloud), changes(local), tolerance)
        stepped += match_steps(steps(cloud), steps(local))
    peak = lag_peak(lag for _, lag in equal)
    if peak is None or peak.matches < 10 or peak.matches < 3 * peak.by_chance:
        return [], sorted(stepped)
    near = 1.5 * LAG_BIN_S
    return sorted(p for p in equal if abs(p[1] - peak.lag) <= near), sorted(stepped)


def report_delay(capture: Capture, panel: str) -> None:
    """Q4: how long after its cloud time a reading arrives locally, meters apart from branches."""
    for circuits, name in ((False, "lugs"), (True, "circuits")):
        equal, stepped = local_delay(capture, panel, circuits=circuits)
        for how, lags in (("equal values", equal), ("steps", stepped)):
            show(f"{name}, by {how}", [lag for _, lag in lags])
            slope = drift_ms_per_hour(lags)
            if slope is not None:
                print(f"    drift {slope:+.0f} ms/hour")
        shares = [
            step.first_share
            for key in capture.shared(panel, circuits=circuits)
            for step in steps(capture.cloud[key])
        ]
        partial = sum(1 for share in shares if share < 0.95)
        print(f"  {name}: {partial} of {len(shares)} cloud steps pass through a partial sample")


def cross_panel(capture: Capture) -> dict[str, Lags]:
    """Return the fed panel's step time - the upstream's, on each clock."""
    return {
        name: match_steps(
            steps(source.get((UPSTREAM, "lugs:downstream"), [])),
            steps(source.get((FED, "lugs:upstream"), [])),
        )
        for name, source in (("cloud time", capture.cloud), ("local arrival", capture.local))
    }


def report_marks(capture: Capture) -> None:
    """Report the time from each keypress to the first step at the fed panel's main meter."""
    for name, source in (("cloud time", capture.cloud), ("local arrival", capture.local)):
        found = steps(source.get((FED, "lugs:upstream"), []))
        delays = []
        for mark in capture.marks:
            after = [s.at - mark for s in found if abs(s.size) >= 500 and -2 <= s.at - mark <= 10]
            delays += after[:1]
        show(f"{name} - keypress", delays)


def report(capture: Capture) -> None:
    """Print every question's numbers."""
    print("Clock: NTP offset of this Mac", [round(o * 1000, 1) for _, o in capture.ntp], "ms")
    print("Events:")
    for event in capture.events:
        print(f"  {event}")
    for panel in (UPSTREAM, FED):
        print(f"\n== {panel} ==\nQ1 epoch_millis")
        report_epoch(capture, panel)
        print("Q3 local publishing")
        report_bursts(capture, panel)
        print("Q4 local arrival - epoch_millis")
        report_delay(capture, panel)
    print("\n== Both panels ==\nQ1 same load step, MAIN 16 - MAIN 40")
    for name, lags in cross_panel(capture).items():
        show(name, [lag for _, lag in lags])
    print("Keypress reference")
    report_marks(capture)
    print("Q2 undecoded numbers in the frames")
    report_numbers(capture)
    print(f"Q6 MQTT 5 properties on local messages: {dict(capture.mqtt5) or 'none'}")


# --- charts --------------------------------------------------------------------------

INK, MUTED = "#191919", "#666666"
COLORS = {UPSTREAM: "#257de0", FED: "#f47230"}


def charts(capture: Capture, out: Path) -> list[Path]:
    """Write one PNG per question that has data."""
    import matplotlib as mpl  # noqa: PLC0415 - only charts need it

    mpl.use("Agg")
    mpl.rcParams.update(
        {
            "font.size": 10,
            "axes.formatter.useoffset": False,
            "text.color": INK,
            "axes.labelcolor": MUTED,
            "axes.titlecolor": INK,
            "axes.titlelocation": "left",
            "axes.spines.top": False,
            "axes.spines.right": False,
            "axes.edgecolor": "#cccccc",
            "xtick.color": MUTED,
            "ytick.color": MUTED,
        }
    )
    from matplotlib import pyplot as plt  # noqa: PLC0415

    written: list[Path] = []

    def histograms(name: str, title: str, xlabel: str, data: dict[str, list[float]]) -> None:
        if not any(data.values()):
            return
        fig, axes = plt.subplots(len(data), 1, figsize=(8, 2.6 * len(data)), sharex=True)
        for ax, (panel, values) in zip(axes, data.items(), strict=True):
            limits = spread(values)
            if limits:
                # The far tails would flatten the rest; the report has their size.
                values = [v for v in values if limits["p5"] * 0.5 <= v <= limits["p95"] * 1.5]
                ax.hist(values, bins=60, color=COLORS[panel], edgecolor="white", linewidth=0.5)
            ax.set_title(f"{panel}: {title}")
            ax.set_ylabel("count")
        axes[-1].set_xlabel(xlabel)
        save(fig, name)

    def save(fig: Any, name: str) -> None:
        path = out.with_name(f"{out.stem}-{name}.png")
        fig.tight_layout()
        fig.savefig(path, dpi=150)
        plt.close(fig)
        written.append(path)

    spacing, periods = {}, {}
    for panel in COLORS:
        epochs = [f["epoch_ms"] for f in power_frames(capture, panel)]
        spacing[panel] = [float(b - a) for a, b in itertools.pairwise(epochs)]
        starts = [b.start for b in bursts(capture.meter[panel])]
        periods[panel] = [(b - a) * 1000 for a, b in itertools.pairwise(starts)]
    histograms("frame-spacing", "time between cloud frames", "epoch_millis spacing, ms", spacing)
    histograms("publish-cycle", "time between local bursts", "arrival spacing, ms", periods)

    begin = min((f["at"] for frames in capture.frames.values() for f in frames), default=0.0)
    fig, ax = plt.subplots(figsize=(8, 4))
    for panel, color in COLORS.items():
        equal, stepped = local_delay(capture, panel, circuits=False)
        lags = equal or stepped
        minutes = [(t - begin) / 60 for t, _ in lags]
        ax.scatter(minutes, [lag * 1000 for _, lag in lags], s=14, color=color, label=panel)
    if any(collection.get_offsets().size for collection in ax.collections):
        ax.set_title("Lugs power: local arrival minus epoch_millis")
        ax.set_xlabel("minutes into the capture")
        ax.set_ylabel("ms")
        ax.legend(frameon=False)
        save(fig, "local-delay")
    else:
        plt.close(fig)
    return written


def main() -> int:
    """Report on the capture named on the command line."""
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    path = Path(sys.argv[1])
    capture = Capture.read(path)
    report(capture)
    for chart in charts(capture, path):
        print(f"Wrote {chart}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
