"""The analysis against made-up captures whose true delays are known."""

from __future__ import annotations

import base64
import json
from pathlib import Path
import random
import threading
from types import SimpleNamespace

from analyze import (
    Capture,
    bursts,
    charts,
    clock_offset,
    cross_panel,
    drift_ms_per_hour,
    held,
    lag_peak,
    local_delay,
    match_steps,
    report,
    steps,
)
from calibrate import burst_delay, change_lag, meter_offsets, signal
from capture import (
    HA_STATUS,
    CloudPanel,
    HomeAssistant,
    Writer,
    device_labels,
    frame_fields,
    number_leaves,
    safe_payload,
    watch_home_assistant,
)
from ebus_panel_sim import load_reference_capture
import httpx
import pytest
from span_client import cloud_ably
from span_client.cloud_pb import field_message, field_string, field_varint

EPOCH = 1_800_000_000.0
DELAYS = {"MAIN 40": 0.8, "MAIN 16": 1.3}


def test_a_step_after_a_long_silence_is_kept() -> None:
    """An unchanged value is not republished; the step that ends the silence still counts."""
    found = steps([(0, 0.0), (20, 1500.0), (21, 1501.0)])
    assert [(s.at, s.size, s.first_share) for s in found] == [(20, 1500.0, 1.0)]


def test_held_repeats_the_value_until_the_next_arrival() -> None:
    assert held([(0, 5.0), (10, 9.0)]) == [(0, 5.0), (9.999, 5.0), (10, 9.0)]


def test_a_switch_seen_through_a_partial_sample_is_one_step() -> None:
    (step,) = steps([(0, 0.0), (1, 600.0), (2, 1500.0), (3, 1500.0)])
    assert (step.at, step.size, step.first_share) == (1, 1500.0, 0.4)


def test_ambiguous_steps_are_not_matched() -> None:
    cloud = steps([(0, 0.0), (10, 1500.0), (11, 1500.0)])
    once = steps([(0, 0.0), (10.5, 1500.0), (12, 1500.0)])
    cycling = steps([(0, 0.0), (8, 1500.0), (12, 0.0), (16, 1500.0)])
    assert match_steps(cloud, once) == [(10, 0.5)]
    assert match_steps(cloud, cycling) == []


def test_lag_peak_finds_the_shared_lag_among_chance_matches() -> None:
    rng = random.Random(1)
    peak = lag_peak(
        [rng.gauss(0.8, 0.03) for _ in range(60)] + [rng.uniform(-15, 15) for _ in range(300)]
    )
    assert peak is not None
    assert peak.lag == pytest.approx(0.8, abs=0.11)
    assert peak.matches > 5 * max(peak.by_chance, 1)


def test_bursts_split_on_silence() -> None:
    found = bursts([(0, "a"), (0.05, "b"), (1.0, "a"), (1.1, "b")])
    assert [(b.start, round(b.duration, 2), b.messages) for b in found] == [
        (0, 0.05, 2),
        (1.0, 0.1, 2),
    ]


def test_drift_and_clock_offset() -> None:
    assert drift_ms_per_hour([(0, 0.1), (1800, 0.15), (3600, 0.2)]) == pytest.approx(100)
    assert clock_offset([(0, 0.0), (100, 0.01)], 50) == pytest.approx(0.005)
    assert clock_offset([], 50) == 0.0


# --- what the capture lets through -------------------------------------------------


def test_payloads_that_could_identify_the_house_are_dropped() -> None:
    assert safe_payload("meter/active-power", "-12.5") == "-12.5"
    assert safe_payload("switch/relay", "CLOSED") == "CLOSED"
    assert safe_payload("info/serial-number", "12345") is None
    assert safe_payload("connection/feeds-device-id", "ab-1234") is None
    assert safe_payload("grid/note", "ab-1234-c5d67") is None
    assert safe_payload("$description", "{}") is None


def test_devices_are_labelled_by_kind_and_spaces_with_no_ids() -> None:
    tree = {
        device_id: {"$description": json.dumps(dict(device.description)), **device.properties}
        for device_id, device in load_reference_capture("r202639-d").tree.items()
    }
    labels = device_labels(tree)
    assert {"panel", "lugs:upstream", "lugs:downstream"} <= set(labels.values())
    assert sum(label.startswith("circuit:") for label in labels.values()) > 5
    assert len(set(labels.values())) == len(labels)
    assert not any(device_id in label for device_id in tree for label in labels.values())


def _frame(body: bytes, epoch_ms: int) -> bytes:
    site = field_message(2, field_message(1, field_string(1, "secret-site-id")))
    push = field_varint(1, 1) + field_message(2, field_varint(1, epoch_ms)) + field_message(3, body)
    return site + field_message(16, field_message(3, push))


def test_a_power_frame_is_decoded_and_labelled_by_spaces() -> None:
    channel = field_message(3, field_varint(3, 2 * 1_500_250))  # zig-zag milliwatts
    sample = field_varint(2, 21) + field_varint(4, 100) + field_message(11, channel)
    block = field_message(1, field_string(1, "secret-resource")) + field_message(2, sample)
    fields = frame_fields(_frame(field_message(3, block), 1234), {21: (11, 9)})
    assert (fields["epoch_ms"], fields["kind"]) == (1234, "power")
    assert fields["w"] == {"circuit:9/11": 1500.25}
    paths = dict(fields["n"])
    assert paths["16.3.3.3.2.4"] == 100
    assert not any(path.startswith("16.3.3.3.2.11") for path in paths)
    assert "secret" not in json.dumps(fields)


@pytest.mark.parametrize("interval", [100, 1000, 60_000])
def test_an_interval_field_survives_even_when_its_bytes_are_printable(interval: int) -> None:
    raw = field_message(3, field_message(2, field_varint(4, interval)))
    assert list(number_leaves(raw, skip_decoded=False)) == [("3.2.4", interval)]


def test_a_streamed_frame_is_written_with_ablys_time_and_its_arrival(tmp_path: Path) -> None:
    message = {
        "encoding": "base64",
        "timestamp": 999,
        "data": base64.b64encode(_frame(b"", 1234)).decode(),
    }
    client = httpx.Client(
        transport=httpx.MockTransport(
            lambda _request: httpx.Response(
                200, text=f"event: message\ndata: {json.dumps(message)}\n\n"
            )
        )
    )
    path = tmp_path / "captures" / "stream.jsonl"
    writer = Writer(path)
    account = SimpleNamespace(access_token=lambda: "not-a-jwt")
    panel = CloudPanel("MAIN 16", "site", account, writer)
    cloud_ably.stream_frames("token", "channel", panel._handle_frame, client=client)
    writer.close()
    (record,) = [json.loads(line) for line in path.read_text().splitlines()]
    assert (record["k"], record["panel"], record["kind"]) == ("cloud", "MAIN 16", "lean")
    assert (record["ably_ms"], record["epoch_ms"]) == (999, 1234)
    assert record["wall"] > 0
    assert record["mono"] > 0


def test_the_probe_stops_when_home_assistant_loses_a_panel(tmp_path: Path) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        lost = request.url.path.endswith(HA_STATUS[1])
        return httpx.Response(200, json={"state": "off" if lost else "on"})

    ha = HomeAssistant("token")
    ha._client = httpx.Client(base_url="http://ha.test", transport=httpx.MockTransport(answer))
    writer = Writer(tmp_path / "captures" / "guard.jsonl")
    stop = threading.Event()
    guard = threading.Thread(target=watch_home_assistant, args=(ha, writer, stop), daemon=True)
    guard.start()
    assert stop.wait(10)
    guard.join()
    writer.close()


# --- a whole capture ---------------------------------------------------------------


def _made_up_capture() -> list[dict]:
    """Ten minutes: 1 Hz samples stamped in cloud time, arriving locally at a fixed delay."""
    rng = random.Random(7)
    records: list[dict] = [{"k": "ntp", "wall": int(EPOCH * 1e9), "offset_s": 0.0, "error_s": 0.01}]
    for second in range(600):
        load = 1500.0 if (second // 45) % 2 else 0.0
        watts = 400 + load + rng.uniform(-8, 8)
        for panel, delay in DELAYS.items():
            at = EPOCH + second
            lugs = {"lugs:upstream": watts, "lugs:downstream": 0.0}
            if panel == "MAIN 40":
                lugs = {"lugs:upstream": watts + 900 + rng.uniform(-8, 8), "lugs:downstream": watts}
            circuit = {"circuit:9/11": load + rng.uniform(5, 9)}
            records.append(
                {
                    "k": "cloud",
                    "panel": panel,
                    "wall": int((at + 2 + rng.uniform(0, 0.3)) * 1e9),
                    "ably_ms": int((at + 1.5) * 1000),
                    "epoch_ms": int(at * 1000),
                    "kind": "power",
                    "w": lugs | circuit,
                    "flows": {},
                    "n": [["16.3.3.4", 2]],
                }
            )
            for i, (label, value) in enumerate((lugs | circuit).items()):
                sign = -1 if label.startswith("circuit:") else 1
                records.append(
                    {
                        "k": "local",
                        "panel": panel,
                        "wall": int((at + delay + i * 0.005) * 1e9),
                        "d": label,
                        "p": "meter/active-power",
                        "v": f"{sign * value:.1f}",
                    }
                )
    return sorted(records, key=lambda r: r["wall"])


@pytest.fixture(name="made_up", scope="module")
def _made_up() -> Capture:
    return Capture(_made_up_capture())


@pytest.mark.parametrize("panel", list(DELAYS))
@pytest.mark.parametrize("circuits", [False, True])
def test_the_known_delay_is_recovered_both_ways(
    made_up: Capture, panel: str, circuits: bool
) -> None:
    equal, stepped = local_delay(made_up, panel, circuits=circuits)
    assert len(equal) > 300
    assert len(stepped) >= 10
    for lags in (equal, stepped):
        assert sorted(lag for _, lag in lags)[len(lags) // 2] == pytest.approx(
            DELAYS[panel], abs=0.02
        )


def test_panels_agree_on_cloud_time_and_differ_by_their_delays_locally(made_up: Capture) -> None:
    lags = cross_panel(made_up)
    assert {round(lag, 2) for _, lag in lags["cloud time"]} == {0.0}
    assert {round(lag, 1) for _, lag in lags["local arrival"]} == {0.5}


def test_averages_over_a_minute_are_left_out(made_up: Capture) -> None:
    average = {
        "k": "cloud",
        "panel": "MAIN 40",
        "wall": int((EPOCH + 75) * 1e9),
        "ably_ms": None,
        "epoch_ms": int(EPOCH * 1000),
        "kind": "power",
        "w": {"lugs:upstream": 1.0},
        "flows": {},
        "n": [["16.3.3.4", 3]],
    }
    capture = Capture([*_made_up_capture(), average])
    assert capture.cloud == made_up.cloud


def test_a_short_burst_finds_the_delay(made_up: Capture) -> None:
    key = ("MAIN 16", "lugs:upstream")
    cloud = [s for s in made_up.cloud[key] if 100 <= s[0] - EPOCH < 130]
    assert burst_delay([cloud], [made_up.local[key]], 0.051) == pytest.approx(1.3, abs=0.02)
    assert burst_delay([[]], [made_up.local[key]], 0.051) is None


def test_change_lag_finds_which_meter_trails() -> None:
    rng = random.Random(5)
    load = [(float(t), rng.uniform(0, 30)) for t in range(60)]
    late = [(t + 0.95, v) for t, v in load]
    lag, r = change_lag(signal(load), signal(late), 10, 30)
    assert (round(lag, 2), round(r, 2)) == (0.95, 1.0)
    assert change_lag(signal(late), signal(load), 10, 30)[0] == pytest.approx(-0.95)


def test_meter_offset_needs_no_cloud(made_up: Capture) -> None:
    records = [r for r in _made_up_capture() if r["k"] != "cloud"]
    windows = meter_offsets(Capture(records), 30)["MAIN 16 main meter after MAIN 40 feed-through"]
    assert {round(lag, 1) for _, lag, _ in windows} == {0.5}


def test_unrelated_streams_give_no_delay(made_up: Capture) -> None:
    """Values that never correspond must not produce a figure by chance."""
    rng = random.Random(3)
    records = [r for r in _made_up_capture() if r["k"] != "local"]
    records += [
        {
            "k": "local",
            "panel": "MAIN 40",
            "wall": int((EPOCH + second) * 1e9),
            "d": "lugs:upstream",
            "p": "meter/active-power",
            "v": f"{rng.uniform(1290, 1310):.1f}",
        }
        for second in range(600)
    ]
    assert local_delay(Capture(records), "MAIN 40", circuits=False)[0] == []


def test_the_report_and_charts_run(made_up: Capture, tmp_path: Path, capsys) -> None:
    pytest.importorskip("matplotlib")
    report(made_up)
    assert "Q6 MQTT 5 properties on local messages: none" in capsys.readouterr().out
    assert len(charts(made_up, tmp_path / "made-up.jsonl")) == 3


def test_a_capture_with_nothing_in_it_still_reports(capsys) -> None:
    report(Capture([]))
    assert "too few" in capsys.readouterr().out
