# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright 2026 Jeff Millar, WA1HCO
"""Tell WS Hub that SDR Hub exists (skim-v1 heartbeat), so its Skimmers table
shows a clickable Open link. Silent when WS Hub is not running."""

from __future__ import annotations

import json
import socket
import threading
import urllib.request
from typing import Any, Callable, Dict, Optional

from . import __version__

HEARTBEAT_S = 15.0


def hostname_slug() -> str:
    name = socket.gethostname().split(".")[0].lower()
    return "".join(c if c.isalnum() or c in "-_" else "-" for c in name) or "pc"


def build_heartbeat(ui_url: str, status: Dict[str, Any], seq: int) -> Dict[str, Any]:
    beat: Dict[str, Any] = {
        "type": "heartbeat",
        "name": "SDR Hub",
        "kind": "sdr",
        "modes": [],
        "host": hostname_slug(),
        "ui_url": ui_url,
        "version": __version__,
        "seq": seq,
    }
    radio = status.get("radio")
    if radio and status.get("running"):
        half = float(radio.get("usable_hz") or 0) / 2.0
        centre = float(radio.get("center_hz") or 0)
        if half > 0 and centre > 0:
            beat["spans"] = [{"lo_hz": int(centre - half), "hi_hz": int(centre + half)}]
        beat["receiver"] = str(radio.get("name") or "")
        beat["antenna"] = str(radio.get("antenna") or "")
    return beat


def post_events(base_url: str, source_id: str, events: list, timeout: float = 2.0) -> bool:
    body = json.dumps({"v": 1, "source_id": source_id, "events": events}).encode("utf-8")
    req = urllib.request.Request(
        base_url.rstrip("/") + "/api/skim/v1/events",
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return 200 <= resp.status < 300
    except Exception:
        return False


class HeartbeatThread(threading.Thread):
    def __init__(self, base_url: str, ui_url: str, get_status: Callable[[], Dict[str, Any]],
                 interval_s: float = HEARTBEAT_S) -> None:
        super().__init__(daemon=True, name="wshub-heartbeat")
        self.base_url = base_url
        self.ui_url = ui_url
        self.get_status = get_status
        self.interval_s = interval_s
        self.source_id = "sdr-hub-" + hostname_slug()
        self.seq = 0
        self.connected = False
        self._stop_evt = threading.Event()

    def beat(self) -> bool:
        self.seq += 1
        try:
            status = self.get_status()
        except Exception:
            status = {}
        ok = post_events(self.base_url, self.source_id, [build_heartbeat(self.ui_url, status, self.seq)])
        self.connected = ok
        return ok

    def run(self) -> None:
        while True:
            self.beat()
            if self._stop_evt.wait(self.interval_s):
                break

    def stop(self) -> None:
        self._stop_evt.set()
        post_events(self.base_url, self.source_id, [{"type": "source_offline"}], timeout=1.0)
