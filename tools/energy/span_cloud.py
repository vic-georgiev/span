"""SPAN's metered energy history, read outside Home Assistant.

`python tools/energy/span_cloud.py` signs in once and keeps SPAN's token, never the
password, in `TOKEN_STORE`. Everything here only reads.
"""

from __future__ import annotations

from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
import getpass
from pathlib import Path
import sys
import time
from typing import Any
import uuid

import httpx

# `span_client` alone, so the tool does not load Home Assistant.
sys.path.insert(
    0, str(Path(__file__).resolve().parents[2] / "custom_components" / "span_panel" / "cloud")
)

from span_client import backend, cloud_auth, cloud_grpc, cloud_history
from span_client.cloud_history import Bucket, Resolution

__all__ = ["Bucket", "PanelHistory", "Resolution", "panels"]

TOKEN_STORE = Path.home() / ".config" / "span-energy" / "span-token.json"
TIME_ZONE = "America/Los_Angeles"


class PanelHistory:
    """One panel's meters: which there are, and what they counted."""

    def __init__(self, site: backend.SiteInfo) -> None:
        """Listen to the panel's stream until it names its meters, then stop."""
        self.model = site.model
        stream = backend.CloudBackend(
            TOKEN_STORE,
            # A device of its own, so Home Assistant's channel is left alone.
            str(uuid.uuid5(uuid.NAMESPACE_URL, f"span-energy/{site.site_id}")),
            user_id=cloud_auth.user_id_from_token(cloud_auth.access_token_from_store(TOKEN_STORE)),
            site_id=site.site_id,
        )
        stream.probe(timeout=90)
        self.meters: Mapping[str, Mapping[int, str]] = stream._energy_targets
        self.circuits = [
            node for meters in self.meters.values() for node in meters.values() if node != "site"
        ]
        self.labels = stream.circuit_labels()

    def fetch(
        self, start_ms: int, end_ms: int, resolution: Resolution
    ) -> dict[str, tuple[Bucket, ...]]:
        """Every meter's intervals in one window, by meter; one request."""
        request = cloud_history.build_request(
            self.meters,
            start_ms=start_ms,
            end_ms=end_ms,
            resolution=resolution,
            time_zone=TIME_ZONE,
        )
        answer = cloud_history.parse_response(_call(request))
        return {
            self.meters[one.resource_id][one.instance_id]: one.buckets
            for one in answer
            if one.instance_id in self.meters.get(one.resource_id, {})
        }


def panels() -> list[PanelHistory]:
    """Every panel on the account."""
    token = cloud_auth.access_token_from_store(TOKEN_STORE)
    with ThreadPoolExecutor() as pool:
        return list(pool.map(PanelHistory, backend.discover_sites(token)))


def _call(request: bytes) -> bytes:
    """Ask for history, trying again when the connection fails."""
    for wait in (2, 10, None):
        try:
            token = cloud_auth.access_token_from_store(TOKEN_STORE)
            with cloud_grpc.CloudGrpcClient(token) as grpc:
                return bytes(grpc.call(cloud_history.METHOD, request))
        except (httpx.TransportError, cloud_grpc.GrpcError):
            if wait is None:
                raise
            time.sleep(wait)
    raise AssertionError("unreachable")


def sign_in() -> None:
    """Ask for the SPAN account and keep its token."""
    tokens: Any = cloud_auth.authenticate(
        input("SPAN email: ").strip(), getpass.getpass("SPAN password (hidden): ")
    )
    cloud_auth.save_tokens(TOKEN_STORE, tokens)
    print("Signed in.")  # noqa: T201 - a command-line tool


if __name__ == "__main__":
    try:
        sign_in()
    except cloud_auth.CloudAuthError as err:
        raise SystemExit(f"Not signed in: {err}") from None
