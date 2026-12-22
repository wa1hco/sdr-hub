# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright 2026 Jeff Millar, WA1HCO
"""Thin client for skimmers: subscribe to an IQ slice and read complex64 samples.

    from sdr_hub.client import SdrHubClient
    hub = SdrHubClient()
    if hub.available():
        with hub.subscribe("CW-Skim 2m", center_hz=144_180_000, bandwidth_hz=160_000,
                           rate_hz=192_000) as sub:
            for iq in sub.blocks():       # numpy complex64 arrays
                ...
"""

from __future__ import annotations

import http.client
import json
import struct
from typing import Any, Dict, Iterator, Optional, Tuple

import numpy as np

DEFAULT_URL = "http://127.0.0.1:8789"
_FRAME = struct.Struct("<4sHHIIIddI")


class SdrHubError(RuntimeError):
    pass


class Subscription:
    """An open IQ slice. Close it (or leave the with-block) to free it."""

    def __init__(self, client: "SdrHubClient", info: Dict[str, Any]) -> None:
        self.client = client
        self.info = info
        self.slice_id = int(info["slice_id"])
        self.rate_hz = float(info["rate_hz"])
        self.center_hz = float(info["center_hz"])
        self.dropped = 0
        self._conn: Optional[http.client.HTTPConnection] = None

    def __enter__(self) -> "Subscription":
        return self

    def __exit__(self, *exc: Any) -> None:
        self.close()

    def frames(self) -> Iterator[Tuple[Dict[str, Any], np.ndarray]]:
        """Yield (meta, samples) for each framed block until the hub closes the stream."""
        conn = http.client.HTTPConnection(self.client.host, self.client.port, timeout=10)
        self._conn = conn
        conn.request("GET", "/api/sdr/v1/stream/%d?framed=1" % self.slice_id)
        resp = conn.getresponse()
        if resp.status != 200:
            raise SdrHubError("stream refused: HTTP %d" % resp.status)
        while True:
            head = resp.read(_FRAME.size)
            if len(head) < _FRAME.size:
                return
            magic, _ver, fmt, sid, seq, n, centre, rate, dropped = _FRAME.unpack(head)
            if magic != b"SDRH":
                raise SdrHubError("bad frame header")
            width = 4 if fmt == 1 else 8
            raw = _read_exact(resp, n * width)
            if len(raw) < n * width:
                return
            if fmt == 1:
                ints = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32767.0
                iq = (ints[0::2] + 1j * ints[1::2]).astype(np.complex64)
            else:
                iq = np.frombuffer(raw, dtype="<c8").astype(np.complex64)
            self.dropped = dropped
            self.rate_hz = rate
            yield {"seq": seq, "center_hz": centre, "rate_hz": rate, "dropped": dropped}, iq

    def blocks(self) -> Iterator[np.ndarray]:
        for _meta, iq in self.frames():
            yield iq

    def close(self) -> None:
        if self._conn is not None:
            try:
                self._conn.close()
            except Exception:
                pass
            self._conn = None
        try:
            self.client._request("DELETE", "/api/sdr/v1/subscribe/%d" % self.slice_id)
        except SdrHubError:
            pass


def _read_exact(resp: Any, n: int) -> bytes:
    chunks = []
    got = 0
    while got < n:
        part = resp.read(n - got)
        if not part:
            break
        chunks.append(part)
        got += len(part)
    return b"".join(chunks)


class SdrHubClient:
    def __init__(self, url: str = DEFAULT_URL) -> None:
        rest = url.split("://", 1)[-1].rstrip("/")
        host, _, port = rest.partition(":")
        self.host = host or "127.0.0.1"
        self.port = int(port or 8789)

    def _request(self, method: str, path: str, body: Optional[Dict[str, Any]] = None, timeout: float = 10.0) -> Dict[str, Any]:
        conn = http.client.HTTPConnection(self.host, self.port, timeout=timeout)
        try:
            data = json.dumps(body).encode("utf-8") if body is not None else None
            headers = {"Content-Type": "application/json"} if data else {}
            conn.request(method, path, body=data, headers=headers)
            resp = conn.getresponse()
            payload = resp.read()
        except (OSError, http.client.HTTPException) as exc:
            raise SdrHubError("SDR Hub is not reachable: %s" % exc)
        finally:
            conn.close()
        try:
            obj = json.loads(payload.decode("utf-8")) if payload else {}
        except ValueError:
            obj = {}
        if resp.status >= 400:
            raise SdrHubError(str(obj.get("error") or "HTTP %d" % resp.status))
        return obj

    def available(self) -> bool:
        try:
            return bool(self._request("GET", "/healthz", timeout=1.5).get("ok"))
        except SdrHubError:
            return False

    def inventory(self) -> Dict[str, Any]:
        return self._request("GET", "/api/sdr/v1/inventory")

    def status(self) -> Dict[str, Any]:
        return self._request("GET", "/api/sdr/v1/status")

    def subscribe(self, client: str, center_hz: float, bandwidth_hz: float, rate_hz: float,
                  fmt: str = "cf32") -> Subscription:
        info = self._request("POST", "/api/sdr/v1/subscribe", {
            "client": client, "center_hz": center_hz, "bandwidth_hz": bandwidth_hz,
            "rate_hz": rate_hz, "format": fmt})
        return Subscription(self, info)
