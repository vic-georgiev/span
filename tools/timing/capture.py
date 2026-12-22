# ruff: noqa: T201 - a command-line tool, which answers by printing
"""Record both panels' local MQTT streams and SPAN's cloud frames, for timing analysis.

Read-only: it registers a client on each panel, subscribes, and never publishes.
Credentials are typed at hidden prompts and stay in this process's memory. See README.md.
"""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import Iterator
from datetime import datetime
import getpass
import json
import logging
import os
from pathlib import Path
import queue
import re
import subprocess
import sys
import threading
import time
from typing import Any
import uuid

import httpx
import paho.mqtt.client as mqtt
from span_panel_api import (
    build_panel_ssl_context,
    ca_fingerprint,
    download_ca_cert,
    register_v2,
)

# `span_client` alone, so the tool does not load Home Assistant.
sys.path.insert(
    0, str(Path(__file__).resolve().parents[2] / "custom_components" / "span_panel" / "cloud")
)

from span_client import backend, cloud_ably, cloud_auth
from span_client.cloud_pb import ProtoError, iter_fields
from span_client.cloud_telemetry import decode_frame

PANELS = {"MAIN 40": "192.168.50.252", "MAIN 16": "192.168.50.251"}
HA_URL = "http://192.168.1.15:8123"
HA_STATUS = (
    "binary_sensor.utility_wall_span_panel_panel_status",
    "binary_sensor.laundry_room_span_panel_16_panel_status",
)
MAX_CLOUD_MINUTES = 120
# The retained tree arrives on subscribing; labels need it, so writing waits this long.
LABEL_WAIT_S = 15.0
SNTP_EVERY_S = 600.0
CAPTURES = Path(__file__).parent / "captures"

_ENUM = re.compile(r"[A-Z][A-Z_]{0,30}|true|false")
_SPACES = re.compile(r"[\d, ]+")
# Measurements already decoded by name, and so left out of a frame's raw leaves.
_DECODED = re.compile(r"16\.3\.3\.(2\.2|3\.2\.(11|12|14))\.")


class Writer:
    """One JSONL file, written by its own thread so that no receiver waits on the disk."""

    def __init__(self, path: Path) -> None:
        """Open the file readable by this user only."""
        path.parent.mkdir(mode=0o700, exist_ok=True)
        self._file = os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w")
        self._queue: queue.SimpleQueue[dict[str, Any] | None] = queue.SimpleQueue()
        self.counts: dict[str, int] = {}
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def put(self, kind: str, /, **fields: Any) -> None:
        """Queue one record, stamped now unless it carries its receive time."""
        now = {"wall": time.time_ns(), "mono": time.monotonic_ns()}
        self._queue.put({"k": kind, **now, **fields})

    def _run(self) -> None:
        while (record := self._queue.get()) is not None:
            key = f"{record['k']} {record.get('panel', '')}".strip()
            self.counts[key] = self.counts.get(key, 0) + 1
            self._file.write(json.dumps(record, separators=(",", ":")) + "\n")

    def close(self) -> None:
        """Write what is queued and close the file."""
        self._queue.put(None)
        self._thread.join()
        self._file.close()


# --- local -------------------------------------------------------------------------


def device_labels(tree: dict[str, dict[str, str]]) -> dict[str, str]:
    """Device id to a label that identifies nobody: its kind, direction or breaker spaces.

    Spaces, unlike `masked_labels`' numbering, are what the cloud reports alike, so
    a circuit gets the same label from both sides.
    """
    labels: dict[str, str] = {}
    counts: dict[str, int] = {}
    for device_id in sorted(tree):
        topics = tree[device_id]
        try:
            kind = str(json.loads(topics["$description"])["type"]).rsplit(".", 1)[-1]
        except (KeyError, TypeError, ValueError):
            kind = "undescribed"
        spaces = topics.get("info/spaces", "")
        direction = topics.get("info/direction")
        if kind == "distribution-enclosure":
            label = "panel"
        elif kind == "lugs" and direction in ("UPSTREAM", "DOWNSTREAM"):
            label = f"lugs:{direction.lower()}"
        elif kind == "circuit" and _SPACES.fullmatch(spaces):
            label = circuit_label(int(space) for space in re.findall(r"\d+", spaces))
        else:
            label = kind
        counts[label] = counts.get(label, 0) + 1
        labels[device_id] = label if counts[label] == 1 else f"{label}#{counts[label]}"
    return labels


def circuit_label(spaces: Iterator[int] | tuple[int, ...]) -> str:
    """Name a circuit by its breaker spaces, as both sides report them."""
    return "circuit:" + "/".join(str(space) for space in sorted(spaces))


def safe_payload(prop: str, payload: str) -> str | None:
    """Return a payload that cannot identify the house, else None.

    Numbers and enums outside `info` and `connection`, which hold serials and ids.
    """
    if prop == "$state":
        return payload
    if prop.startswith(("$", "info/", "connection/")):
        return None
    try:
        float(payload)
    except ValueError:
        return payload if _ENUM.fullmatch(payload) else None
    return payload


def mqtt5_extras(message: mqtt.MQTTMessage) -> dict[str, Any]:
    """Return the MQTT 5 properties a message carries, user property values only if safe."""
    properties = getattr(message, "properties", None)
    if properties is None or properties.isEmpty():
        return {}
    extras = dict(properties.json())
    if "UserProperty" in extras:
        extras["UserProperty"] = [
            [name, safe_payload("", value)] for name, value in properties.UserProperty
        ]
    return {
        name: value if isinstance(value, (int, float, list)) else "<present>"
        for name, value in extras.items()
    }


class LocalPanel:
    """A subscribe-only MQTT connection to one panel."""

    def __init__(self, label: str, host: str, credentials: Any, ca_pem: str) -> None:
        """Hold what a connection needs; `credentials` is the registration's answer."""
        self.label = label
        self._host = host
        self._credentials = credentials
        self._ca_pem = ca_pem

    def open(self, writer: Writer) -> None:
        """Connect with MQTT 5, or 3.1.1 where the broker refuses it, and subscribe."""
        self._writer = writer
        self._tree: dict[str, dict[str, str]] = {}
        self._held: list[tuple[str, str, dict[str, Any]]] = []
        self._labels: dict[str, str] | None = None
        self._label_at = float("inf")
        for protocol in (mqtt.MQTTProtocolVersion.MQTTv5, mqtt.MQTTProtocolVersion.MQTTv311):
            if self._connect(protocol):
                writer.put("mqtt", panel=self.label, event="protocol", value=protocol.name)
                return
        raise ConnectionError(f"{self.label}: broker accepted neither MQTT 5 nor 3.1.1")

    def _connect(self, protocol: mqtt.MQTTProtocolVersion) -> bool:
        ready = threading.Event()
        client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2, protocol=protocol)
        client.username_pw_set(
            self._credentials.ebus_broker_username, self._credentials.ebus_broker_password
        )
        client.tls_set_context(build_panel_ssl_context(self._ca_pem))
        client.reconnect_delay_set(min_delay=5, max_delay=60)

        def on_connect(_client: Any, _data: Any, _flags: Any, reason: Any, _props: Any) -> None:
            self._writer.put("mqtt", panel=self.label, event="connect", value=str(reason))
            if not reason.is_failure:
                self._label_at = min(self._label_at, time.monotonic() + LABEL_WAIT_S)
                client.subscribe("ebus/5/#", qos=0)
                ready.set()

        def on_disconnect(_client: Any, _data: Any, _flags: Any, reason: Any, _props: Any) -> None:
            self._writer.put("mqtt", panel=self.label, event="disconnect", value=str(reason))

        client.on_connect = on_connect
        client.on_disconnect = on_disconnect
        client.on_message = self._on_message
        client.connect(self._host, self._credentials.ebus_broker_mqtts_port)
        client.loop_start()
        self._client = client
        if ready.wait(10):
            return True
        self.close()
        return False

    def close(self) -> None:
        """Disconnect."""
        self._client.disconnect()
        self._client.loop_stop()

    def _on_message(self, _client: Any, _data: Any, message: mqtt.MQTTMessage) -> None:
        stamps = {"wall": time.time_ns(), "mono": time.monotonic_ns()}
        parts = message.topic.split("/", 3)
        if len(parts) < 4:
            return
        device_id, prop = parts[2], parts[3]
        payload = message.payload.decode("utf-8", "replace")
        fields: dict[str, Any] = {**stamps, "v": safe_payload(prop, payload)}
        if message.retain:
            fields["retain"] = 1
        if extras := mqtt5_extras(message):
            fields["mqtt5"] = extras
        if self._labels is not None:
            self._write(device_id, prop, fields)
            return
        self._tree.setdefault(device_id, {})[prop] = payload
        self._held.append((device_id, prop, fields))
        if time.monotonic() >= self._label_at:
            self._labels = device_labels(self._tree)
            for held in self._held:
                self._write(*held)
            self._held.clear()
            self._tree.clear()

    def _write(self, device_id: str, prop: str, fields: dict[str, Any]) -> None:
        label = (self._labels or {}).get(device_id, "unlabelled")
        self._writer.put("local", panel=self.label, d=label, p=prop, **fields)


async def register(label: str, host: str) -> LocalPanel:
    """Register `timing-probe` on one panel, as the config flow does: CA first, then HTTPS."""
    ca_pem = await download_ca_cert(host)
    print(f"{label} certificate authority: {ca_fingerprint(ca_pem)}")
    passphrase = getpass.getpass(f"{label} passphrase (hidden): ")
    credentials = await register_v2(
        host, "timing-probe", passphrase, ssl_context=build_panel_ssl_context(ca_pem)
    )
    if not credentials.ebus_broker_password:
        raise ConnectionError(f"{label}: registered, but the panel gave no broker password")
    return LocalPanel(label, host, credentials, ca_pem)


# --- cloud -------------------------------------------------------------------------


def number_leaves(raw: bytes, *, skip_decoded: bool, prefix: str = "") -> Iterator[tuple[str, int]]:
    """Every varint by field path; text is dropped, and the named measurements on request.

    Only text of eight characters or more is taken for text: a short message, such as
    one holding a small `interval_millisecs`, can happen to be printable too.
    """
    for number, wire, value in iter_fields(raw):
        path = f"{prefix}{number}"
        if skip_decoded and _DECODED.match(f"{path}."):
            continue
        if wire == 0 and isinstance(value, int):
            yield path, value
        elif wire == 2 and isinstance(value, bytes):
            try:
                if len(value) >= 8 and value.decode().isprintable():
                    continue
            except UnicodeDecodeError:
                pass
            try:
                nested = list(number_leaves(value, skip_decoded=skip_decoded, prefix=f"{path}."))
            except (ProtoError, ValueError, IndexError):
                continue
            yield from nested


def frame_fields(raw: bytes, spaces: dict[int, tuple[int, ...]]) -> dict[str, Any]:
    """Return what one frame says: its time, its powers in watts, its undecoded numbers."""
    frame = decode_frame(raw)
    watts: dict[str, float] = {}
    for sample in (sample for samples in frame.resources.values() for sample in samples):
        if sample.kind == "panel":
            if sample.power_w is not None:
                watts["lugs:upstream"] = sample.power_w
            if sample.feedthrough is not None and sample.feedthrough.power_w is not None:
                watts["lugs:downstream"] = sample.feedthrough.power_w
        elif sample.power_w is not None:
            known = spaces.get(sample.instance_id)
            label = circuit_label(known) if known else f"instance:{sample.instance_id}"
            watts[label] = sample.power_w
    return {
        "epoch_ms": frame.epoch_millis,
        "kind": "power" if watts else "lean",
        "w": watts,
        "flows": frame.site_flows,
        "n": list(number_leaves(raw, skip_decoded=bool(watts))),
    }


# When the frame being handled was received, and Ably's own time for it. One stream
# runs per thread, and it hands each frame over on the thread that received it.
_envelope = threading.local()
_decode_message_data = cloud_ably.decode_message_data


def _decode_and_stamp(sse_data: str) -> bytes | None:
    _envelope.stamps = {"wall": time.time_ns(), "mono": time.monotonic_ns()}
    try:
        _envelope.ably_ms = json.loads(sse_data).get("timestamp")
    except (AttributeError, ValueError):
        _envelope.ably_ms = None
    raw: bytes | None = _decode_message_data(sse_data)
    return raw


cloud_ably.decode_message_data = _decode_and_stamp


class Account:
    """The SPAN sign-in, in memory only."""

    def __init__(self, email: str, password: str) -> None:
        """Sign in."""
        self._lock = threading.Lock()
        self._tokens = cloud_auth.authenticate(email, password)

    def access_token(self) -> str:
        """Return a token that has not expired."""
        with self._lock:
            if self._tokens.expired:
                if self._tokens.refresh_token is None:
                    raise cloud_auth.CloudAuthError("no refresh token")
                self._tokens = cloud_auth.refresh(self._tokens.refresh_token)
            return str(self._tokens.access_token)


class CloudPanel(backend.CloudBackend):
    """The integration's cloud stream for one panel, writing frames instead of readings."""

    def __init__(self, label: str, site_id: str, account: Account, writer: Writer) -> None:
        """Use a new device id, so Home Assistant's own channel is left alone."""
        super().__init__(
            Path(os.devnull),  # unused: `_access_token` reads the account in memory
            str(uuid.uuid4()),
            user_id=cloud_auth.user_id_from_token(account.access_token()),
            site_id=site_id,
        )
        self.label = label
        self._account = account
        self._writer = writer

    def _access_token(self) -> str:
        return self._account.access_token()

    def _handle_frame(self, raw: bytes) -> None:
        try:
            spaces = {number: info.spaces for number, info in self._circuits.items()}
            fields = frame_fields(raw, spaces)
        except Exception as exc:  # noqa: BLE001 - a bad frame must not end the stream
            self._writer.put("cloud_error", panel=self.label, value=type(exc).__name__)
            return
        self._last_frame = time.monotonic()
        self._writer.put(
            "cloud", panel=self.label, ably_ms=_envelope.ably_ms, **_envelope.stamps, **fields
        )


def cloud_sites(account: Account) -> dict[str, str]:
    """Panel label to site id, for the two panels of this investigation."""
    sites = {site.model: site.site_id for site in backend.discover_sites(account.access_token())}
    if missing := set(PANELS) - set(sites):
        raise LookupError(f"not on this SPAN account: {', '.join(sorted(missing))}")
    return {label: sites[label] for label in PANELS}


# --- guard, clock and run ------------------------------------------------------------


class HomeAssistant:
    """Reads the integration's two connection sensors, and nothing else."""

    def __init__(self, token: str) -> None:
        """Hold the token for this process only."""
        self._client = httpx.Client(
            base_url=HA_URL, headers={"Authorization": f"Bearer {token}"}, timeout=5
        )

    def states(self) -> dict[str, str]:
        """Return each sensor's state."""
        found = {}
        for entity in HA_STATUS:
            response = self._client.get(f"/api/states/{entity}")
            response.raise_for_status()
            found[entity] = str(response.json()["state"])
        return found


def watch_home_assistant(ha: HomeAssistant, writer: Writer, stop: threading.Event) -> None:
    """End the capture when a panel's connection drops, or can no longer be checked."""
    failures = 0
    last: dict[str, str] = {}
    while not stop.wait(2):
        try:
            states = ha.states()
            failures = 0
        except (httpx.HTTPError, KeyError, ValueError):
            failures += 1
            if failures < 5:
                continue
            states = dict.fromkeys(HA_STATUS, "unreadable")
        if states != last:
            writer.put("ha", states=list(states.values()))
            last = states
        if any(state != "on" for state in states.values()):
            print("\nHome Assistant's SPAN connection is not on. Stopping the probe.")
            stop.set()


def record_clock_offset(writer: Writer) -> None:
    """Record how far this Mac's clock is from Apple's NTP servers, in seconds."""
    try:
        result = subprocess.run(
            ["/usr/bin/sntp", "time.apple.com"], capture_output=True, text=True, timeout=15
        )
        found = re.search(r"([+-]\d+\.\d+) \+/- (\d+\.\d+)", result.stdout + result.stderr)
    except subprocess.TimeoutExpired:
        found = None
    offset, error = (float(found[1]), float(found[2])) if found else (None, None)
    writer.put("ntp", offset_s=offset, error_s=error)


def watch_clock(writer: Writer, stop: threading.Event) -> None:
    """Record the clock offset through the capture."""
    while not stop.wait(SNTP_EVERY_S):
        record_clock_offset(writer)


def capture(
    name: str,
    minutes: float,
    panels: list[LocalPanel],
    account: Account,
    sites: dict[str, str],
    ha: HomeAssistant,
) -> bool:
    """Record for `minutes`; Enter marks a load switch. False if it was stopped early."""
    path = CAPTURES / f"{datetime.now():%Y%m%d-%H%M%S}-{name}.jsonl"
    writer = Writer(path)
    stop = threading.Event()
    opened: list[LocalPanel] = []
    started: list[CloudPanel] = []
    watchers = [
        threading.Thread(target=watch_home_assistant, args=(ha, writer, stop)),
        threading.Thread(target=watch_clock, args=(writer, stop)),
    ]
    finished = False
    try:
        record_clock_offset(writer)
        for watcher in watchers:
            watcher.start()
        for panel in panels:
            panel.open(writer)
            opened.append(panel)
        for label, site in sites.items():
            cloud = CloudPanel(label, site, account, writer)
            cloud.start(lambda _schema: None, lambda _reading: None)
            started.append(cloud)
        print(f"Recording {name} for {minutes:g} min. Enter marks a load switch; q ends it.")
        finished = run_until(time.monotonic() + minutes * 60, writer, stop)
    finally:
        stop.set()
        for panel in opened:
            panel.close()
        for cloud in started:
            cloud.stop()
        for watcher in watchers:
            if watcher.ident is not None:
                watcher.join()
        record_clock_offset(writer)
        writer.close()
        print(f"Wrote {path}")
        for key, count in sorted(writer.counts.items()):
            print(f"  {key}: {count}")
    return finished


_typed: queue.SimpleQueue[tuple[str, dict[str, int]]] = queue.SimpleQueue()


def read_keyboard() -> None:
    """Stamp each line as it is typed."""
    for line in sys.stdin:
        _typed.put((line.strip(), {"wall": time.time_ns(), "mono": time.monotonic_ns()}))


def run_until(deadline: float, writer: Writer, stop: threading.Event) -> bool:
    """Mark load switches until the deadline (True), or `q` or a stop (False)."""
    marks = 0
    while not stop.is_set():
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return True
        try:
            line, stamps = _typed.get(timeout=min(0.5, remaining))
        except queue.Empty:
            continue
        if line == "q":
            return False
        marks += 1
        writer.put("mark", number=marks, **stamps)
        print(f"  mark {marks}")
    return False


def main() -> int:
    """Sign in, register, then record the smoke test and, on `go`, the long capture."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--smoke", type=float, default=10, help="smoke test, minutes")
    parser.add_argument("--long", type=float, default=75, help="long capture, minutes; 0 for none")
    args = parser.parse_args()
    if args.smoke + args.long > MAX_CLOUD_MINUTES:
        parser.error(f"at most {MAX_CLOUD_MINUTES} minutes of cloud streaming per run")
    # The libraries' logs name serials and channels.
    logging.disable(logging.CRITICAL)

    try:
        # Panels last: each registration leaves a client on the panel.
        ha = HomeAssistant(getpass.getpass("Home Assistant token (hidden): "))
        if any(state != "on" for state in ha.states().values()):
            print("Home Assistant's SPAN connection is not on, so nothing was started.")
            return 1
        account = Account(input("SPAN email: ").strip(), getpass.getpass("SPAN password: "))
        sites = cloud_sites(account)
        panels = [asyncio.run(register(label, host)) for label, host in PANELS.items()]

        threading.Thread(target=read_keyboard, daemon=True).start()
        finished = capture("smoke", args.smoke, panels, account, sites, ha)
        if not finished or args.long <= 0:
            return 0
        print("Paused and disconnected. Type go for the long capture, or q to end.")
        while (line := _typed.get()[0]) != "go":
            if line == "q":
                return 0
        capture("long", args.long, panels, account, sites, ha)
    except KeyboardInterrupt:
        print("\nStopped.")
        return 1
    except Exception as exc:  # noqa: BLE001 - the text can quote serials or tokens
        status = getattr(exc, "status_code", None)
        print(f"Failed: {type(exc).__name__}" + (f" (HTTP {status})" if status else ""))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
