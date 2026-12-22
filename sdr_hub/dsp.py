# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright 2026 Jeff Millar, WA1HCO
"""Signal processing for SDR Hub: slicing (shift + two-stage decimation),
spectrum analysis and narrow-band demodulation.

Everything here works on blocks of complex64 IQ and keeps its own filter state,
so a stream can be cut into blocks of any size without glitches.
"""

from __future__ import annotations

import math
from typing import List, Optional, Tuple

import numpy as np
from scipy import signal

# Share of the output rate that stays flat and alias-free (+-40 % of the rate).
PASS_FRACTION = 0.4


def factor_stages(decim: int) -> List[int]:
    """Split a decimation factor into one or two stages (largest stage first)."""
    decim = max(1, int(decim))
    if decim <= 1:
        return []
    best: Optional[Tuple[int, int]] = None
    for b in range(2, int(math.isqrt(decim)) + 1):
        if decim % b == 0:
            best = (decim // b, b)
    if best is None:
        return [decim]
    return [best[0], best[1]]


def _stage_taps(f_in: float, m: int, rate_out: float, atten_db: float = 60.0) -> np.ndarray:
    """Low-pass taps for one decimation stage; length is a multiple of m plus one."""
    f_out = f_in / m
    pass_edge = PASS_FRACTION * rate_out
    stop_edge = f_out - PASS_FRACTION * rate_out
    stop_edge = max(stop_edge, pass_edge * 1.05)
    width = (stop_edge - pass_edge) / (f_in / 2.0)
    numtaps, beta = signal.kaiserord(atten_db, min(max(width, 1e-4), 1.0))
    numtaps = max(numtaps, 2 * m + 1)
    q = int(math.ceil((numtaps - 1) / m))
    length = q * m + 1
    cutoff = 0.5 * (pass_edge + stop_edge)
    taps = signal.firwin(length, cutoff, window=("kaiser", beta), fs=f_in)
    return taps.astype(np.float64)


class FirDecimator:
    """Stateful FIR low-pass plus decimation by an integer factor."""

    def __init__(self, taps: np.ndarray, m: int) -> None:
        self.taps = np.asarray(taps, dtype=np.float64)
        self.m = int(m)
        self.length = len(self.taps)
        if (self.length - 1) % self.m:
            raise ValueError("tap count must be a multiple of the decimation plus one")
        self.q = (self.length - 1) // self.m
        self.history = np.zeros(self.length - 1, dtype=np.complex64)
        self.phase = 0

    def process(self, x: np.ndarray) -> np.ndarray:
        x = np.asarray(x, dtype=np.complex64)
        n = len(x)
        if n == 0:
            return np.zeros(0, dtype=np.complex64)
        if n <= self.phase:
            self.phase -= n
            self.history = np.concatenate([self.history, x])[-(self.length - 1):]
            return np.zeros(0, dtype=np.complex64)
        nout = (n - 1 - self.phase) // self.m + 1
        buf = np.concatenate([self.history, x])
        full = signal.upfirdn(self.taps, buf[self.phase:], up=1, down=self.m)
        y = full[self.q:self.q + nout].astype(np.complex64)
        self.phase = self.phase + nout * self.m - n
        self.history = buf[-(self.length - 1):]
        return y


class Slicer:
    """Cut one narrow slice out of a wide IQ stream.

    Shift the wanted centre to zero, then decimate in at most two filtered
    stages. The output rate is sample_rate / decimation, which is reported as
    rate_hz because the decimation must be a whole number.
    """

    def __init__(self, sample_rate_hz: float, offset_hz: float, rate_hz: float) -> None:
        self.sample_rate_hz = float(sample_rate_hz)
        self.offset_hz = float(offset_hz)
        self.decim = max(1, int(round(self.sample_rate_hz / float(rate_hz))))
        self.rate_hz = self.sample_rate_hz / self.decim
        self._w = -2.0 * math.pi * self.offset_hz / self.sample_rate_hz
        self._phase = 0.0
        self._rot_cache: Optional[Tuple[int, np.ndarray]] = None
        self.stages: List[FirDecimator] = []
        f_in = self.sample_rate_hz
        for m in factor_stages(self.decim):
            self.stages.append(FirDecimator(_stage_taps(f_in, m, self.rate_hz), m))
            f_in /= m

    def _rotator(self, n: int) -> np.ndarray:
        if self._rot_cache is None or self._rot_cache[0] != n:
            k = np.arange(n, dtype=np.float64)
            self._rot_cache = (n, np.exp(1j * self._w * k).astype(np.complex64))
        return self._rot_cache[1]

    def process(self, x: np.ndarray) -> np.ndarray:
        x = np.asarray(x, dtype=np.complex64)
        n = len(x)
        if n == 0:
            return np.zeros(0, dtype=np.complex64)
        if self.offset_hz != 0.0:
            start = np.complex64(np.exp(1j * self._phase))
            x = x * (self._rotator(n) * start)
            self._phase = (self._phase + self._w * n) % (2.0 * math.pi)
        for stage in self.stages:
            x = stage.process(x)
        return x


class SpectrumAnalyzer:
    """Averaged power spectrum in dBFS per bin for a live display."""

    def __init__(self, nfft: int = 4096, out_bins: int = 1024) -> None:
        self.nfft = int(nfft)
        self.out_bins = int(out_bins)
        self.window = signal.windows.hann(self.nfft).astype(np.float32)
        self._norm = float(np.sum(self.window)) ** 2
        self._acc = np.zeros(self.nfft, dtype=np.float64)
        self._count = 0

    def add(self, block: np.ndarray, max_segments: int = 8) -> None:
        block = np.asarray(block, dtype=np.complex64)
        if len(block) < self.nfft:
            return
        nseg = min(max_segments, len(block) // self.nfft)
        if nseg < 1:
            return
        starts = np.linspace(0, len(block) - self.nfft, nseg).astype(int)
        segs = np.stack([block[s:s + self.nfft] for s in starts]) * self.window
        spec = np.fft.fft(segs, axis=1)
        self._acc += np.sum(spec.real ** 2 + spec.imag ** 2, axis=0)
        self._count += nseg

    def pending(self) -> int:
        return self._count

    def result(self) -> Optional[dict]:
        """Return the averaged frame and reset, or None when nothing was added."""
        if self._count == 0:
            return None
        power = self._acc / (self._count * self._norm)
        self._acc[:] = 0.0
        self._count = 0
        db = 10.0 * np.log10(np.maximum(np.fft.fftshift(power), 1e-20))
        # Ignore the edge roll-off and the DC spike when judging noise and peak.
        n = len(db)
        lo, hi = int(n * 0.07), int(n * 0.93)
        inner = db[lo:hi].copy()
        mid = n // 2
        inner[max(mid - lo - 2, 0):mid - lo + 3] = np.median(inner)
        noise = float(np.median(inner))
        peak_i = int(np.argmax(inner))
        peak = float(inner[peak_i])
        group = max(1, n // self.out_bins)
        usable = (n // group) * group
        shown = db[:usable].reshape(-1, group).max(axis=1)
        return {
            "bins": shown,
            "noise_db": noise,
            "peak_db": peak,
            "peak_frac": (peak_i + lo) / float(n) - 0.5,
        }


MODES = ("cw", "usb", "lsb", "am", "nfm")
CW_PITCH_HZ = 600.0


def mode_plan(mode: str) -> Tuple[float, float, float]:
    """Return (shift_hz, filter_low_hz, filter_high_hz) for a mode.

    The slicer is centred on dial + shift_hz, so the wanted signal lands at
    -shift_hz in the baseband, where a complex band-pass keeps low..high.
    CW uses a 600 Hz pitch; SSB keeps the sideband next to the dial.
    """
    mode = mode.lower()
    if mode == "cw":
        return (-CW_PITCH_HZ, CW_PITCH_HZ - 250.0, CW_PITCH_HZ + 250.0)
    if mode == "usb":
        return (0.0, 250.0, 2800.0)
    if mode == "lsb":
        return (0.0, -2800.0, -250.0)
    if mode == "am":
        return (0.0, -4500.0, 4500.0)
    if mode == "nfm":
        return (0.0, -8000.0, 8000.0)
    raise ValueError("unknown mode " + mode)


class Demodulator:
    """Stateful demodulator from complex baseband (centred on the dial) to audio."""

    def __init__(self, mode: str, rate_hz: float) -> None:
        self.mode = mode.lower()
        self.rate_hz = float(rate_hz)
        shift, lo, hi = mode_plan(self.mode)
        self.shift_hz = shift
        width = hi - lo
        numtaps = int(max(63, min(401, 6.0 * self.rate_hz / max(width, 200.0)))) | 1
        lp = signal.firwin(numtaps, width / 2.0, fs=self.rate_hz)
        centre = 0.5 * (hi + lo)
        n = np.arange(numtaps) - (numtaps - 1) / 2.0
        self.taps = (lp * np.exp(2j * np.pi * centre * n / self.rate_hz)).astype(np.complex64)
        self._zi = np.zeros(numtaps - 1, dtype=np.complex64)
        self._last = np.complex64(1.0)
        self._dc = 0.0
        self._gain = 1.0
        if self.mode == "nfm":
            self._post = signal.firwin(65, 3400.0, fs=self.rate_hz).astype(np.float64)
            self._post_zi = np.zeros(64)
            self._fm_scale = self.rate_hz / (2.0 * np.pi * 5000.0)

    def _agc(self, audio: np.ndarray, target: float = 0.25) -> np.ndarray:
        peak = float(np.max(np.abs(audio))) if len(audio) else 0.0
        want = target / max(peak, 1e-6) if peak > 1e-9 else self._gain
        want = min(want, 1e5)
        rate = 0.6 if want < self._gain else 0.05
        self._gain += (want - self._gain) * rate
        return audio * self._gain

    def process(self, iq: np.ndarray) -> np.ndarray:
        iq = np.asarray(iq, dtype=np.complex64)
        if len(iq) == 0:
            return np.zeros(0, dtype=np.float32)
        y, self._zi = signal.lfilter(self.taps, 1.0, iq, zi=self._zi)
        y = y.astype(np.complex64)
        if self.mode in ("cw", "usb", "lsb"):
            return np.clip(self._agc(y.real.astype(np.float64)), -1, 1).astype(np.float32)
        if self.mode == "am":
            env = np.abs(y).astype(np.float64)
            self._dc += (float(np.mean(env)) - self._dc) * 0.2
            return np.clip(self._agc(env - self._dc), -1, 1).astype(np.float32)
        # nfm
        prev = np.concatenate([[self._last], y[:-1]])
        self._last = y[-1]
        ang = np.angle(y * np.conj(prev)).astype(np.float64)
        aud = ang * self._fm_scale * 0.5
        aud, self._post_zi = signal.lfilter(self._post, 1.0, aud, zi=self._post_zi)
        return np.clip(aud, -1, 1).astype(np.float32)


def to_pcm16(audio: np.ndarray) -> bytes:
    return (np.clip(audio, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()


def to_cs16(iq: np.ndarray) -> bytes:
    arr = np.empty(len(iq) * 2, dtype="<i2")
    arr[0::2] = np.clip(iq.real * 32767.0, -32768, 32767)
    arr[1::2] = np.clip(iq.imag * 32767.0, -32768, 32767)
    return arr.tobytes()
