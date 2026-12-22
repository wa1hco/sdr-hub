# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright 2026 Jeff Millar, WA1HCO
"""Hardware owners: each Source opens one radio once and yields IQ blocks."""

from __future__ import annotations

import math
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

from .inventory import SIM_ID, Radio


class SourceError(RuntimeError):
    """A radio could not be opened or configured (message is shown to the user)."""


class Source:
    """Interface: open, read blocks, retune, close."""

    antennas: List[str]

    def __init__(self, center_hz: float, sample_rate_hz: float, antenna: str, gain_db: Optional[float]) -> None:
        self.center_hz = float(center_hz)
        self.sample_rate_hz = float(sample_rate_hz)
        self.antenna = antenna
        self.gain_db = gain_db  # None means automatic gain
        self.antennas = []
        self.notes: List[str] = []

    def open(self) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def read(self, n: int) -> Optional[np.ndarray]:  # pragma: no cover - interface
        raise NotImplementedError

    def set_center(self, hz: float) -> None:
        self.center_hz = float(hz)

    def set_gain(self, gain_db: Optional[float]) -> None:
        self.gain_db = gain_db

    def set_antenna(self, antenna: str) -> None:
        self.antenna = antenna

    def close(self) -> None:  # pragma: no cover - interface
        pass


# ---------------------------------------------------------------- simulator

# (absolute Hz, kind, level in full-scale amplitude, extra)
SIM_SIGNALS: List[Tuple[float, str, float, Any]] = [
    (7_030_000.0, "cw", 0.020, "CQ TEST DE WA1HCO"),
    (7_041_500.0, "cw", 0.008, "CQ DE K1ABC K1ABC"),
    (7_057_000.0, "cw", 0.004, "QRZ DE N1XYZ"),
    (7_074_000.0, "carrier", 0.003, None),
    (14_025_300.0, "cw", 0.015, "CQ DX DE W2SZ"),
    (14_074_000.0, "carrier", 0.006, None),
    (14_195_000.0, "ssb", 0.010, None),
    (21_030_000.0, "cw", 0.010, "CQ CQ DE K1TTT"),
    (28_330_000.0, "ssb", 0.012, None),
    (50_125_000.0, "ssb", 0.010, None),
    (50_313_000.0, "carrier", 0.004, None),
    (50_070_000.0, "cw", 0.006, "CQ 6 DE W1AW"),
    (144_050_000.0, "cw", 0.010, "CQ DE K1JT"),
    (144_174_000.0, "carrier", 0.005, None),
    (144_390_000.0, "nfm", 0.030, None),
    (145_170_000.0, "nfm", 0.025, None),
    (146_520_000.0, "nfm", 0.040, None),
    (146_940_000.0, "nfm", 0.060, None),
    (147_120_000.0, "nfm", 0.020, None),
]

KEY_RATE_HZ = 500  # resolution of the simulated Morse keying envelope

MORSE = {
    "A": ".-", "B": "-...", "C": "-.-.", "D": "-..", "E": ".", "F": "..-.", "G": "--.", "H": "....",
    "I": "..", "J": ".---", "K": "-.-", "L": ".-..", "M": "--", "N": "-.", "O": "---", "P": ".--.",
    "Q": "--.-", "R": ".-.", "S": "...", "T": "-", "U": "..-", "V": "...-", "W": ".--", "X": "-..-",
    "Y": "-.--", "Z": "--..", "0": "-----", "1": ".----", "2": "..---", "3": "...--", "4": "....-",
    "5": ".....", "6": "-....", "7": "--...", "8": "---..", "9": "----.",
}


def morse_keying(text: str, wpm: float, rate_hz: float) -> np.ndarray:
    """On/off keying envelope (float32 0/1) for the text, then a pause."""
    unit = 1.2 / wpm
    elems: List[Tuple[int, float]] = []
    for word in text.split():
        for ch in word:
            for sym in MORSE.get(ch, ""):
                elems.append((1, unit * (1 if sym == "." else 3)))
                elems.append((0, unit))
            elems.append((0, unit * 2))
        elems.append((0, unit * 4))
    elems.append((0, unit * 12))
    parts = [np.full(max(1, int(d * rate_hz)), v, dtype=np.float32) for v, d in elems]
    return np.concatenate(parts)


class SimSource(Source):
    """Deterministic made-up band: noise plus CW, carriers, voice-like SSB and NFM.

    Runs at the requested sample rate in real time so the display behaves like a
    live radio. Signals inside the captured span are rendered; others are skipped.
    """

    def __init__(self, center_hz: float, sample_rate_hz: float, antenna: str = "Sim antenna",
                 gain_db: Optional[float] = None, realtime: bool = True, seed: int = 1) -> None:
        super().__init__(center_hz, sample_rate_hz, antenna, gain_db)
        self.antennas = ["Sim antenna"]
        self.realtime = realtime
        self._rng = np.random.default_rng(seed)
        self._n = 0  # samples produced so far
        self._t0 = 0.0
        self._noise: Optional[np.ndarray] = None
        self._tables: Dict[Tuple[int, int], np.ndarray] = {}
        self._keys: Dict[int, np.ndarray] = {}
        self._closed = False

    def open(self) -> None:
        self._noise = (self._rng.standard_normal(1 << 18) + 1j * self._rng.standard_normal(1 << 18)).astype(np.complex64)
        self._t0 = time.monotonic()
        self._n = 0

    def _signals(self) -> List[Tuple[float, str, float, Any]]:
        half = 0.42 * self.sample_rate_hz
        return [s for s in SIM_SIGNALS if abs(s[0] - self.center_hz) <= half]

    def read(self, n: int) -> Optional[np.ndarray]:
        if self._closed:
            return None
        fs = self.sample_rate_hz
        if self.realtime:
            due = self._t0 + (self._n + n) / fs
            delay = due - time.monotonic()
            if delay > 0:
                time.sleep(min(delay, 0.5))
            elif delay < -2.0:
                self._t0 = time.monotonic() - (self._n / fs)
        gain = 10.0 ** ((self.gain_db if self.gain_db is not None else 20.0) / 20.0) / 10.0
        off = int(self._rng.integers(0, len(self._noise) - 1))
        reps = n // len(self._noise) + 2
        noise = np.tile(self._noise, reps)[off:off + n]
        out = noise * np.float32(0.0015 * gain)
        k = np.arange(n, dtype=np.float64)
        t0 = self._n
        for freq, kind, level, extra in self._signals():
            w = 2.0 * math.pi * (freq - self.center_hz) / fs
            phase0 = (w * t0) % (2.0 * math.pi)
            if kind in ("cw", "carrier"):
                tone = np.exp(1j * (phase0 + w * k)).astype(np.complex64)
                if kind == "cw":
                    key = self._keys.get(id(extra))
                    if key is None:
                        wpm = 18 if freq < 100e6 else 22
                        key = morse_keying(str(extra), wpm, KEY_RATE_HZ)
                        self._keys[id(extra)] = key
                    idx = (((t0 + np.arange(n)) * KEY_RATE_HZ) // int(fs)) % len(key)
                    tone = tone * key[idx]
                out += tone * np.float32(level * gain)
            elif kind == "ssb":
                # voice-like: a few drifting tones inside 300-2700 Hz, syllable gated
                tt = (t0 + k) / fs
                gate = (0.5 + 0.5 * np.sin(2 * math.pi * 3.0 * tt)) ** 2
                sig = np.zeros(n, dtype=np.complex128)
                for f_audio, a in ((450.0, 1.0), (900.0, 0.7), (1500.0, 0.5), (2100.0, 0.3)):
                    sig += a * np.exp(1j * (2 * math.pi * (f_audio + 40 * np.sin(2 * math.pi * 0.7 * tt)) * tt))
                carrier = np.exp(1j * (phase0 + w * k))
                out += (carrier * sig * gate * (level * gain / 2.0)).astype(np.complex64)
            elif kind == "nfm":
                tt = (t0 + k) / fs
                gate = (np.sin(2 * math.pi * 0.4 * tt) > -0.3).astype(np.float64)
                audio = np.sin(2 * math.pi * 1000.0 * tt) + 0.5 * np.sin(2 * math.pi * 1700.0 * tt)
                dev = 3000.0 / 1.5
                inst = phase0 + w * k + (dev / 1000.0) * (-np.cos(2 * math.pi * 1000.0 * tt)) \
                    + (dev / 1700.0) * 0.5 * (-np.cos(2 * math.pi * 1700.0 * tt))
                out += (np.exp(1j * inst) * gate * (level * gain)).astype(np.complex64)
        self._n += n
        return out.astype(np.complex64)

    def close(self) -> None:
        self._closed = True


# ----------------------------------------------------------------- SoapySDR

class SoapySource(Source):
    """One SoapySDR device opened exactly once, streaming CF32."""

    def __init__(self, radio: Radio, center_hz: float, sample_rate_hz: float, antenna: str,
                 gain_db: Optional[float]) -> None:
        super().__init__(center_hz, sample_rate_hz, antenna, gain_db)
        self.radio = radio
        self._dev: Any = None
        self._stream: Any = None
        self._SoapySDR: Any = None
        self._buf: Optional[np.ndarray] = None

    def open(self) -> None:
        try:
            import SoapySDR  # type: ignore
        except Exception as exc:
            raise SourceError("SoapySDR is not installed on this PC (%s)." % exc)
        self._SoapySDR = SoapySDR
        try:
            # Always an argument string: SoapySDR.Device(dict) fails on some builds.
            self._dev = SoapySDR.Device(self.radio.args)
        except Exception as exc:
            raise SourceError(
                "Could not open %s. Another program (for example CW-Skim or SDRconnect) "
                "may be using it. %s" % (self.radio.name, exc)
            )
        dev = self._dev
        rx = SoapySDR.SOAPY_SDR_RX
        try:
            self.antennas = [str(a) for a in dev.listAntennas(rx, 0)]
        except Exception:
            self.antennas = list(self.radio.antennas)
        try:
            dev.setSampleRate(rx, 0, self.sample_rate_hz)
            actual = float(dev.getSampleRate(rx, 0))
            if actual > 0 and abs(actual - self.sample_rate_hz) > 1.0:
                self.notes.append("Radio runs at %.3f MS/s instead of the requested %.3f." % (actual / 1e6, self.sample_rate_hz / 1e6))
                self.sample_rate_hz = actual
            if self.antenna and self.antennas:
                if self.antenna in self.antennas:
                    dev.setAntenna(rx, 0, self.antenna)
                else:
                    self.notes.append("Antenna %r is not offered by this radio; using %s." % (self.antenna, self.antennas[0]))
                    self.antenna = self.antennas[0]
            elif self.antennas:
                self.antenna = str(dev.getAntenna(rx, 0))
            dev.setFrequency(rx, 0, self.center_hz)
            self._apply_gain()
            self._stream = dev.setupStream(rx, SoapySDR.SOAPY_SDR_CF32)
            dev.activateStream(self._stream)
        except Exception as exc:
            self.close()
            raise SourceError("Could not start %s: %s" % (self.radio.name, exc))

    def _apply_gain(self) -> None:
        dev, rx = self._dev, self._SoapySDR.SOAPY_SDR_RX
        try:
            if self.gain_db is None:
                if dev.hasGainMode(rx, 0):
                    dev.setGainMode(rx, 0, True)
            else:
                if dev.hasGainMode(rx, 0):
                    dev.setGainMode(rx, 0, False)
                dev.setGain(rx, 0, float(self.gain_db))
        except Exception as exc:
            self.notes.append("Gain not applied: %s" % exc)

    def read(self, n: int) -> Optional[np.ndarray]:
        if self._dev is None or self._stream is None:
            return None
        if self._buf is None or len(self._buf) != n:
            self._buf = np.zeros(n, dtype=np.complex64)
        got = 0
        out = np.empty(n, dtype=np.complex64)
        deadline = time.monotonic() + 2.0
        while got < n:
            res = self._dev.readStream(self._stream, [self._buf], n - got, timeoutUs=200000)
            ret = int(res.ret)
            if ret > 0:
                out[got:got + ret] = self._buf[:ret]
                got += ret
            elif ret == self._SoapySDR.SOAPY_SDR_TIMEOUT:
                if time.monotonic() > deadline:
                    return None
            elif ret == self._SoapySDR.SOAPY_SDR_OVERFLOW:
                continue
            else:
                return None
        return out

    def set_center(self, hz: float) -> None:
        super().set_center(hz)
        self._dev.setFrequency(self._SoapySDR.SOAPY_SDR_RX, 0, float(hz))

    def set_gain(self, gain_db: Optional[float]) -> None:
        super().set_gain(gain_db)
        self._apply_gain()

    def set_antenna(self, antenna: str) -> None:
        self._dev.setAntenna(self._SoapySDR.SOAPY_SDR_RX, 0, antenna)
        super().set_antenna(antenna)

    def close(self) -> None:
        dev, stream = self._dev, self._stream
        self._dev = None
        self._stream = None
        if dev is not None and stream is not None:
            try:
                dev.deactivateStream(stream)
            except Exception:
                pass
            try:
                dev.closeStream(stream)
            except Exception:
                pass
        # Dropping the last reference releases the hardware.
        del dev


def make_source(radio: Radio, center_hz: float, sample_rate_hz: float, antenna: str,
                gain_db: Optional[float], realtime: bool = True) -> Source:
    if radio.id == SIM_ID:
        return SimSource(center_hz, sample_rate_hz, antenna, gain_db, realtime=realtime)
    if radio.family == "usb":
        return SoapySource(radio, center_hz, sample_rate_hz, antenna, gain_db)
    raise SourceError("%s cannot stream yet (%s)." % (radio.name, radio.note or "not supported in Phase 1"))
