# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright 2026 Jeff Millar, WA1HCO
"""Start SDR Hub: the web server, discovery and the WS Hub heartbeat."""

from __future__ import annotations

import argparse
import signal
import sys
import threading
import webbrowser
from typing import List, Optional

from . import DEFAULT_PORT, __version__, config as cfg
from .client import SdrHubClient
from .hub import Hub
from .inventory import Inventory
from .server import HubServer
from .wshub import HeartbeatThread


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="sdr-hub", description="Shared SDR hub for the skimmers.")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT, help="web page port (default %d)" % DEFAULT_PORT)
    ap.add_argument("--no-browser", action="store_true", help="do not open the page in a browser")
    ap.add_argument("--version", action="store_true")
    args = ap.parse_args(argv)
    if args.version:
        print("sdr-hub " + __version__)
        return 0

    url = "http://127.0.0.1:%d/" % args.port
    # Already running? Then just bring up its page instead of starting a second copy.
    if SdrHubClient(url).available():
        print("SDR Hub is already running at " + url)
        if not args.no_browser:
            webbrowser.open(url)
        return 0

    config = cfg.load()
    inventory = Inventory(config)
    inventory.start()
    hub = Hub(inventory, config)
    try:
        server = HubServer(hub, port=args.port)
    except OSError as exc:
        print("SDR Hub could not start: port %d is busy (%s)" % (args.port, exc), file=sys.stderr)
        return 1

    threading.Thread(target=inventory.refresh, name="inventory", daemon=True).start()
    heartbeat = HeartbeatThread(str(config.get("wshub_url") or "http://127.0.0.1:8787"), url, hub.status)
    heartbeat.start()

    def stop(*_a: object) -> None:
        threading.Thread(target=server.shutdown, daemon=True).start()

    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            signal.signal(sig, stop)
        except (ValueError, OSError):
            pass

    print("SDR Hub %s is running at %s  (Ctrl+C to quit)" % (__version__, url))
    if not args.no_browser:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    finally:
        heartbeat.stop()
        hub.shutdown()
        inventory.stop()
        cfg.save(config)
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
