# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright 2026 Jeff Millar, WA1HCO
"""Small JSON settings file kept in ~/.config/sdr-hub/config.json."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Dict


def config_path() -> Path:
    base = os.environ.get("XDG_CONFIG_HOME") or str(Path.home() / ".config")
    return Path(base) / "sdr-hub" / "config.json"


DEFAULTS: Dict[str, Any] = {
    "kiwi": [],  # [{"name": "Kiwi shack", "host": "192.168.1.60", "port": 8073}]
    "wshub_url": "http://127.0.0.1:8787",
    "last_radio": {},  # remembered per radio id: antenna, gain, center_hz, sample_rate_hz
}


def load(path: Path | None = None) -> Dict[str, Any]:
    path = path or config_path()
    data = dict(DEFAULTS)
    try:
        with open(path, "r", encoding="utf-8") as fh:
            loaded = json.load(fh)
        if isinstance(loaded, dict):
            data.update(loaded)
    except (OSError, ValueError):
        pass
    return data


def save(data: Dict[str, Any], path: Path | None = None) -> None:
    path = path or config_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
        os.replace(tmp, path)
    except OSError:
        pass
