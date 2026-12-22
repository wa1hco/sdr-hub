# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright 2026 Jeff Millar, WA1HCO
"""Unified inventory of every SDR this PC can reach.

* USB radios through SoapySDR (RSPduo, B210, RTL-SDR, Airspy, ...)
* FlexRadio SmartSDR radios heard on the LAN (UDP 4992 discovery broadcasts)
* KiwiSDRs listed in the settings file
* A built-in simulated source, so the whole hub works with no hardware
"""

from __future__ import annotations

import json
import socket
import threading
import time
from dataclasses import dataclass, field, asdict
from typing import Any, Dict, List, Optional

SIM_ID = "sim:demo"

# What we know about a driver before opening it (opening would steal the radio).
STATIC_ANTENNAS = {
    "sdrplay": ["Tuner 1 50 ohm", "Tuner 1 Hi-Z", "Tuner 2 50 ohm"],
    "rtlsdr": ["RX"],
    "airspy": ["RX"],
    "uhd": ["TX/RX", "RX2"],
    "hackrf": ["RX"],
    "lime": ["LNAW"],
}
SAMPLE_RATE_HINTS = {
    "sdrplay": [2.0e6, 3.0e6, 4.0e6, 4.8e6, 5.0e6, 6.0e6, 8.0e6, 10.0e6],
    "rtlsdr": [1.024e6, 1.92e6, 2.048e6, 2.4e6],
    "airspy": [2.5e6, 10.0e6],
    "uhd": [2.0e6, 4.0e6, 5.0e6, 10.0e6],
}
FREQ_RANGE_HINTS = {
    "sdrplay": (1e3, 2.0e9),
    "rtlsdr": (24e6, 1.766e9),
    "airspy": (24e6, 1.75e9),
    "uhd": (70e6, 6.0e9),
}


@dataclass
class Radio:
    id: str
    name: str
    family: str  # sim | usb | flex | kiwi
    driver: str = ""
    serial: str = ""
    address: str = ""
    args: str = ""  # SoapySDR argument string
    antennas: List[str] = field(default_factory=list)
    sample_rates_hz: List[float] = field(default_factory=list)
    freq_range_hz: List[float] = field(default_factory=list)
    gain_range_db: List[float] = field(default_factory=list)
    state: str = "free"  # free | running (held by this hub) | in_use (another program) | seen | configured
    ready: bool = True  # can Phase 1 stream from it?
    note: str = ""

    def to_json(self) -> Dict[str, Any]:
        return asdict(self)


def sim_radio() -> Radio:
    return Radio(
        id=SIM_ID,
        name="Simulated IQ source (demo signals, no hardware)",
        family="sim",
        driver="sim",
        serial="demo",
        antennas=["Sim antenna"],
        sample_rates_hz=[0.2e6, 0.5e6, 1.0e6, 2.0e6, 4.8e6, 5.0e6],
        freq_range_hz=[1.0e5, 2.0e9],
        gain_range_db=[0.0, 60.0],
        note="Made-up CW, FM and SSB signals for trying the display.",
    )


def kwargs_to_dict(kw: Any) -> Dict[str, str]:
    """Turn a SoapySDR Kwargs object (SWIG map) into a plain dict of strings."""
    out: Dict[str, str] = {}
    try:
        keys = list(kw.keys())
    except Exception:
        try:
            return {str(k): str(v) for k, v in dict(kw).items()}
        except Exception:
            return out
    for key in keys:
        try:
            out[str(key)] = str(kw[key])
        except Exception:
            continue
    return out


def format_args(d: Dict[str, str]) -> str:
    """SoapySDR argument string ("driver=sdrplay,serial=XYZ").

    SoapySDR.Device(dict) fails on some builds (0.8.1), so we always pass a string.
    """
    parts = []
    for key in ("driver", "serial", "device_id", "type"):
        val = d.get(key)
        if val and "," not in val and "=" not in val:
            parts.append(key + "=" + val)
    return ",".join(parts)


def soapy_radio_from_kwargs(d: Dict[str, str]) -> Radio:
    driver = d.get("driver", "unknown")
    serial = d.get("serial", "") or d.get("device_id", "") or d.get("addr", "") or d.get("label", "")
    label = d.get("label") or d.get("product") or driver
    if driver == "uhd" and d.get("type") == "b200":
        label = "USRP " + (d.get("product") or "B210")
    name = label.strip()
    if serial and serial not in name:
        name += " " + serial
    ants = list(STATIC_ANTENNAS.get(driver, ["RX"]))
    args = format_args(d)
    state = "free"
    if d.get("available", "true").lower() == "false":
        state = "in_use"
    return Radio(
        id="soapy:%s:%s" % (driver, serial or "0"),
        name=name,
        family="usb",
        driver=driver,
        serial=serial,
        args=args or ("driver=" + driver),
        antennas=ants,
        sample_rates_hz=SAMPLE_RATE_HINTS.get(driver, []),
        freq_range_hz=list(FREQ_RANGE_HINTS.get(driver, (0.0, 0.0))),
        state=state,
    )


def discover_soapy(drivers: Optional[List[str]] = None) -> List[Radio]:
    """List USB/Soapy radios. Returns an empty list when SoapySDR is not installed."""
    try:
        import SoapySDR  # type: ignore
    except Exception:
        return []
    radios: List[Radio] = []
    try:
        found = SoapySDR.Device.enumerate()
    except Exception:
        return []
    for kw in found:
        d = kwargs_to_dict(kw)
        driver = d.get("driver", "")
        if driver in ("audio", "remote", "null") or not driver:
            continue
        if drivers and driver not in drivers:
            continue
        radios.append(soapy_radio_from_kwargs(d))
    return radios


def parse_flex_discovery(payload: bytes) -> Optional[Dict[str, str]]:
    """Pull the fields we need out of a SmartSDR discovery broadcast.

    The broadcast is a VITA-49 packet whose payload is space separated
    key=value text: "discovery_protocol_version=3.0.0.2 model=FLEX-8600
    serial=1234-5678-9012-3456 version=3.5.9 nickname=Shack ip=192.168.1.20 ...".
    """
    try:
        text = payload.decode("latin-1", errors="ignore")
    except Exception:
        return None
    fields: Dict[str, str] = {}
    for token in text.replace("\x00", " ").split():
        if "=" in token:
            k, _, v = token.partition("=")
            if k and k.isidentifier():
                fields[k] = v.strip()
    if "serial" not in fields and "model" not in fields:
        return None
    return fields


def flex_radio_from_fields(fields: Dict[str, str], addr: str) -> Radio:
    serial = fields.get("serial", "")
    model = fields.get("model", "FLEX")
    nick = fields.get("nickname") or fields.get("callsign") or ""
    name = "%s %s" % (model, nick) if nick else model
    ip = fields.get("ip") or addr
    return Radio(
        id="flex:%s" % (serial or ip),
        name=name.strip(),
        family="flex",
        driver="flex",
        serial=serial,
        address=ip,
        state="seen",
        ready=False,
        note="Seen on the network. DAX IQ streaming arrives in Phase 2.",
    )


class FlexListener(threading.Thread):
    """Passive listener for FlexRadio discovery broadcasts on UDP 4992."""

    def __init__(self, port: int = 4992) -> None:
        super().__init__(daemon=True, name="flex-discovery")
        self.port = port
        self.radios: Dict[str, Radio] = {}
        self.seen: Dict[str, float] = {}
        self._stop_evt = threading.Event()
        self._lock = threading.Lock()

    def snapshot(self, max_age_s: float = 60.0) -> List[Radio]:
        now = time.time()
        with self._lock:
            return [r for rid, r in self.radios.items() if now - self.seen.get(rid, 0) <= max_age_s]

    def stop(self) -> None:
        self._stop_evt.set()

    def run(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if hasattr(socket, "SO_REUSEPORT"):
                try:
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
                except OSError:
                    pass
            sock.bind(("", self.port))
            sock.settimeout(1.0)
        except OSError:
            sock.close()
            return
        try:
            while not self._stop_evt.is_set():
                try:
                    data, addr = sock.recvfrom(4096)
                except socket.timeout:
                    continue
                except OSError:
                    break
                fields = parse_flex_discovery(data)
                if not fields:
                    continue
                radio = flex_radio_from_fields(fields, addr[0])
                with self._lock:
                    self.radios[radio.id] = radio
                    self.seen[radio.id] = time.time()
        finally:
            sock.close()


def kiwi_radios(entries: Any) -> List[Radio]:
    radios: List[Radio] = []
    if not isinstance(entries, list):
        return radios
    for e in entries:
        if not isinstance(e, dict) or not e.get("host"):
            continue
        host = str(e["host"])
        port = int(e.get("port") or 8073)
        radios.append(
            Radio(
                id="kiwi:%s:%d" % (host, port),
                name=str(e.get("name") or ("KiwiSDR " + host)),
                family="kiwi",
                driver="kiwi",
                address="%s:%d" % (host, port),
                state="configured",
                ready=False,
                note="Listed in settings. KiwiSDR streaming arrives in Phase 3.",
            )
        )
    return radios


class Inventory:
    """Collects radios from every source. Refresh is explicit, never polled."""

    def __init__(self, config: Dict[str, Any], use_soapy: bool = True, use_flex: bool = True) -> None:
        self.config = config
        self.use_soapy = use_soapy
        self.flex = FlexListener() if use_flex else None
        self._soapy: List[Radio] = []
        self._lock = threading.Lock()
        self.refreshed_at = 0.0
        self.busy_ids: set = set()

    def start(self) -> None:
        if self.flex:
            self.flex.start()

    def stop(self) -> None:
        if self.flex:
            self.flex.stop()

    def refresh(self, enumerate_soapy: bool = True) -> None:
        soapy = discover_soapy() if (self.use_soapy and enumerate_soapy) else None
        with self._lock:
            if soapy is not None:
                self._soapy = soapy
            self.refreshed_at = time.time()

    def radios(self) -> List[Radio]:
        with self._lock:
            out = [sim_radio()] + list(self._soapy)
        if self.flex:
            out += self.flex.snapshot()
        out += kiwi_radios(self.config.get("kiwi"))
        for r in out:
            if r.id in self.busy_ids:
                r.state = "running"
        return out

    def find(self, radio_id: str) -> Optional[Radio]:
        for r in self.radios():
            if r.id == radio_id:
                return r
        return None

    def to_json(self) -> Dict[str, Any]:
        return {
            "radios": [r.to_json() for r in self.radios()],
            "refreshed_at": self.refreshed_at,
            "soapy_available": soapy_available(),
        }


def soapy_available() -> bool:
    try:
        import SoapySDR  # type: ignore  # noqa: F401
        return True
    except Exception:
        return False
