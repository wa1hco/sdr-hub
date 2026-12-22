# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright 2026 Jeff Millar, WA1HCO
"""The hub: owns the one open radio and feeds slices, spectrum and audio."""

from __future__ import annotations

import queue
import struct
import threading
import time
from collections import deque
from typing import Any, Deque, Dict, List, Optional

import numpy as np

from . import dsp
from .capture import Source, SourceError, make_source
from .inventory import Inventory, Radio

USABLE_FRACTION = 0.8  # share of the capture that is flat enough to hand out
FRAME_MAGIC = b"SDRH"
FRAME_HEADER = struct.Struct("<4sHHIIIddI")  # magic, version, format, slice, seq, n, center, rate, dropped


class HubError(Exception):
    """Raised for a request the hub refuses; carries an HTTP status and plain text."""

    def __init__(self, message: str, status: int = 400) -> None:
        super().__init__(message)
        self.status = status


class Worker(threading.Thread):
    """Gets every capture block on its own queue so slow consumers never stall the radio."""

    def __init__(self, name: str, depth: int = 6) -> None:
        super().__init__(daemon=True, name=name)
        self.q: "queue.Queue[Optional[np.ndarray]]" = queue.Queue(maxsize=depth)
        self.blocks_dropped = 0
        self._running = True

    def offer(self, block: np.ndarray) -> None:
        try:
            self.q.put_nowait(block)
        except queue.Full:
            self.blocks_dropped += 1

    def stop(self) -> None:
        self._running = False
        try:
            self.q.put_nowait(None)
        except queue.Full:
            try:
                self.q.get_nowait()
                self.q.put_nowait(None)
            except (queue.Empty, queue.Full):
                pass

    def handle(self, block: np.ndarray) -> None:  # pragma: no cover - interface
        raise NotImplementedError

    def run(self) -> None:
        while self._running:
            try:
                block = self.q.get(timeout=0.5)
            except queue.Empty:
                continue
            if block is None:
                break
            try:
                self.handle(block)
            except Exception:  # keep the worker alive
                continue


class OutQueue:
    """Bounded byte-frame queue between a worker and one HTTP response."""

    def __init__(self, maxlen: int = 64) -> None:
        self._d: Deque[bytes] = deque(maxlen=maxlen)
        self._cv = threading.Condition()
        self.closed = False
        self.dropped_frames = 0

    def put(self, frame: bytes) -> None:
        with self._cv:
            if len(self._d) == self._d.maxlen:
                self.dropped_frames += 1
            self._d.append(frame)
            self._cv.notify()

    def get(self, timeout: float = 1.0) -> Optional[bytes]:
        with self._cv:
            if not self._d and not self.closed:
                self._cv.wait(timeout)
            if self._d:
                return self._d.popleft()
            return None

    def close(self) -> None:
        with self._cv:
            self.closed = True
            self._cv.notify_all()


class Slice(Worker):
    """One skimmer subscription: shift, decimate, queue complex64 frames."""

    def __init__(self, slice_id: int, client: str, center_hz: float, bandwidth_hz: float,
                 rate_hz: float, fmt: str, radio_center: float, radio_rate: float) -> None:
        super().__init__("slice-%d" % slice_id)
        self.slice_id = slice_id
        self.client = client
        self.center_hz = float(center_hz)
        self.bandwidth_hz = float(bandwidth_hz)
        self.fmt = fmt
        self.slicer = dsp.Slicer(radio_rate, center_hz - radio_center, rate_hz)
        self.rate_hz = self.slicer.rate_hz
        self.out = OutQueue()
        self.seq = 0
        self.samples_out = 0
        self.created = time.time()
        self.readers = 0
        self.last_read = time.time()

    def handle(self, block: np.ndarray) -> None:
        iq = self.slicer.process(block)
        if len(iq) == 0:
            return
        payload = dsp.to_cs16(iq) if self.fmt == "cs16" else iq.astype("<c8").tobytes()
        dropped = self.blocks_dropped + self.out.dropped_frames
        header = FRAME_HEADER.pack(FRAME_MAGIC, 1, 1 if self.fmt == "cs16" else 0, self.slice_id,
                                   self.seq & 0xFFFFFFFF, len(iq), self.center_hz, self.rate_hz,
                                   dropped & 0xFFFFFFFF)
        self.seq += 1
        self.samples_out += len(iq)
        self.out.put(header + payload)

    def stop(self) -> None:
        super().stop()
        self.out.close()

    def describe(self) -> Dict[str, Any]:
        return {
            "slice_id": self.slice_id,
            "client": self.client,
            "center_hz": self.center_hz,
            "bandwidth_hz": self.bandwidth_hz,
            "rate_hz": self.rate_hz,
            "format": self.fmt,
            "samples_out": self.samples_out,
            "dropped": self.blocks_dropped + self.out.dropped_frames,
            "streaming": self.readers > 0,
            "age_s": round(time.time() - self.created, 1),
        }


class AudioSession(Worker):
    """One browser listener: tune a narrow slice and demodulate it to 16-bit PCM."""

    def __init__(self, freq_hz: float, mode: str, radio_center: float, radio_rate: float) -> None:
        super().__init__("audio")
        self.freq_hz = float(freq_hz)
        self.mode = mode.lower()
        shift, _lo, _hi = dsp.mode_plan(self.mode)
        self.slicer = dsp.Slicer(radio_rate, (freq_hz + shift) - radio_center, 48000.0)
        self.rate_hz = self.slicer.rate_hz
        self.demod = dsp.Demodulator(self.mode, self.rate_hz)
        self.out = OutQueue(maxlen=40)

    def handle(self, block: np.ndarray) -> None:
        iq = self.slicer.process(block)
        if len(iq) == 0:
            return
        self.out.put(dsp.to_pcm16(self.demod.process(iq)))

    def stop(self) -> None:
        super().stop()
        self.out.close()


class SpectrumWorker(Worker):
    """Builds ~10 frames a second of spectrum for the waterfall."""

    def __init__(self, hub: "Hub", frame_interval_s: float = 0.1) -> None:
        super().__init__("spectrum", depth=4)
        self.hub = hub
        self.analyzer = dsp.SpectrumAnalyzer()
        self.interval = frame_interval_s
        self._last = time.monotonic()
        self.cv = threading.Condition()
        self.frame: Optional[Dict[str, Any]] = None
        self.frame_no = 0

    def handle(self, block: np.ndarray) -> None:
        self.analyzer.add(block, max_segments=3)
        now = time.monotonic()
        if now - self._last < self.interval:
            return
        res = self.analyzer.result()
        self._last = now
        if res is None:
            return
        radio = self.hub.radio
        center = radio.center_hz if radio else 0.0
        rate = radio.sample_rate_hz if radio else 0.0
        frame = {
            "t": time.time(),
            "center_hz": center,
            "sample_rate_hz": rate,
            "bins": [round(float(v), 1) for v in res["bins"]],
            "noise_db": round(res["noise_db"], 1),
            "peak_db": round(res["peak_db"], 1),
            "peak_hz": round(center + res["peak_frac"] * rate),
            "snr_db": round(res["peak_db"] - res["noise_db"], 1),
        }
        with self.cv:
            self.frame = frame
            self.frame_no += 1
            self.cv.notify_all()

    def wait_frame(self, last_no: int, timeout: float = 2.0) -> Optional[Dict[str, Any]]:
        with self.cv:
            if self.frame is None or self.frame_no == last_no:
                self.cv.wait(timeout)
            if self.frame is not None and self.frame_no != last_no:
                return dict(self.frame, n=self.frame_no)
        return None


class ActiveRadio:
    """The one radio the hub has open: a capture thread plus its workers."""

    def __init__(self, hub: "Hub", radio: Radio, source: Source, block_s: float = 0.05) -> None:
        self.hub = hub
        self.radio = radio
        self.source = source
        self.block = max(4096, int(source.sample_rate_hz * block_s))
        self.started = time.time()
        self.center_hz = source.center_hz
        self.sample_rate_hz = source.sample_rate_hz
        self.antenna = source.antenna
        self.gain_db = source.gain_db
        self.error = ""
        self.blocks = 0
        self.samples = 0
        self.running = True
        self.spectrum = SpectrumWorker(hub)
        self.slices: Dict[int, Slice] = {}
        self.audio: List[AudioSession] = []
        self._lock = threading.Lock()
        self._thread = threading.Thread(target=self._run, name="capture", daemon=True)

    def begin(self) -> None:
        self.spectrum.start()
        self._thread.start()

    def _run(self) -> None:
        fails = 0
        while self.running:
            try:
                block = self.source.read(self.block)
            except Exception as exc:
                self.error = str(exc)
                block = None
            if block is None:
                fails += 1
                if fails >= 3 or not self.running:
                    if self.running:
                        self.error = self.error or "The radio stopped sending samples."
                    break
                continue
            fails = 0
            self.blocks += 1
            self.samples += len(block)
            block.flags.writeable = False
            self.spectrum.offer(block)
            with self._lock:
                targets = list(self.slices.values()) + list(self.audio)
            for w in targets:
                w.offer(block)
        self.running = False

    def add_slice(self, sl: Slice) -> None:
        sl.start()
        with self._lock:
            self.slices[sl.slice_id] = sl

    def remove_slice(self, slice_id: int) -> Optional[Slice]:
        with self._lock:
            sl = self.slices.pop(slice_id, None)
        if sl:
            sl.stop()
        return sl

    def add_audio(self, a: AudioSession) -> None:
        a.start()
        with self._lock:
            self.audio.append(a)

    def remove_audio(self, a: AudioSession) -> None:
        with self._lock:
            if a in self.audio:
                self.audio.remove(a)
        a.stop()

    def stop(self) -> None:
        self.running = False
        self._thread.join(timeout=3.0)
        with self._lock:
            workers = list(self.slices.values()) + list(self.audio)
            self.slices.clear()
            self.audio.clear()
        for w in workers:
            w.stop()
        self.spectrum.stop()
        try:
            self.source.close()
        except Exception:
            pass


class Hub:
    """Radio state, subscriptions and the requests the web server makes."""

    def __init__(self, inventory: Inventory, config: Dict[str, Any], realtime_sim: bool = True) -> None:
        self.inventory = inventory
        self.config = config
        self.realtime_sim = realtime_sim
        self.radio: Optional[ActiveRadio] = None
        self._next_slice = 1
        self._lock = threading.RLock()
        self.notice = ""

    # ------------------------------------------------------------ radio
    def start_radio(self, radio_id: str, center_hz: float, sample_rate_hz: float,
                    antenna: str = "", gain_db: Optional[float] = None) -> Dict[str, Any]:
        with self._lock:
            if self.radio and self.radio.running:
                raise HubError("A radio is already running. Stop it first.", 409)
            if self.radio:
                self.radio.stop()
                self.radio = None
            radio = self.inventory.find(radio_id)
            if radio is None:
                raise HubError("That radio is not in the inventory. Try Refresh Inventory.", 404)
            if center_hz <= 0 or sample_rate_hz <= 0:
                raise HubError("Centre frequency and span must be positive.")
            try:
                src = make_source(radio, center_hz, sample_rate_hz, antenna, gain_db, realtime=self.realtime_sim)
                src.open()
            except SourceError as exc:
                raise HubError(str(exc), 409)
            active = ActiveRadio(self, radio, src)
            active.begin()
            self.radio = active
            self.inventory.busy_ids.add(radio.id)
            self.notice = " ".join(src.notes)
            self._remember(radio.id, active)
            return self.status()

    def _remember(self, radio_id: str, active: ActiveRadio) -> None:
        mem = self.config.setdefault("last_radio", {})
        mem[radio_id] = {
            "center_hz": active.center_hz, "sample_rate_hz": active.sample_rate_hz,
            "antenna": active.antenna, "gain_db": active.gain_db,
        }
        self.config["last_radio_id"] = radio_id

    def stop_radio(self) -> Dict[str, Any]:
        with self._lock:
            if self.radio:
                self.inventory.busy_ids.discard(self.radio.radio.id)
                self.radio.stop()
                self.radio = None
            return self.status()

    def tune(self, center_hz: Optional[float] = None, sample_rate_hz: Optional[float] = None,
             antenna: Optional[str] = None, gain_db: Optional[float] = None, auto_gain: bool = False) -> Dict[str, Any]:
        with self._lock:
            act = self.radio
            if act is None or not act.running:
                raise HubError("No radio is running.", 409)
            subscribers = len(act.slices)
            wants_move = (center_hz is not None and abs(center_hz - act.center_hz) > 0.5) or \
                         (sample_rate_hz is not None and abs(sample_rate_hz - act.sample_rate_hz) > 0.5)
            if wants_move and subscribers:
                raise HubError(
                    "%d skimmer(s) are using this radio, so its centre and span are locked. "
                    "Ask them to disconnect, or use another radio." % subscribers, 409)
            if wants_move:
                radio = act.radio
                ant = antenna if antenna is not None else act.antenna
                gain = None if auto_gain else (gain_db if gain_db is not None else act.gain_db)
                c = center_hz if center_hz is not None else act.center_hz
                r = sample_rate_hz if sample_rate_hz is not None else act.sample_rate_hz
                if sample_rate_hz is None or abs(r - act.sample_rate_hz) <= 0.5:
                    # Same rate: a live retune is enough.
                    try:
                        act.source.set_center(c)
                    except Exception as exc:
                        raise HubError("Retune failed: %s" % exc, 409)
                    act.center_hz = c
                    if antenna is not None and antenna != act.antenna:
                        self._set_antenna(act, antenna)
                    if auto_gain or gain_db is not None:
                        act.source.set_gain(gain)
                        act.gain_db = gain
                    self._remember(radio.id, act)
                    return self.status()
                self.inventory.busy_ids.discard(radio.id)
                act.stop()
                self.radio = None
                return self.start_radio(radio.id, c, r, ant, gain)
            if antenna is not None and antenna != act.antenna:
                self._set_antenna(act, antenna)
            if auto_gain or gain_db is not None:
                gain = None if auto_gain else gain_db
                try:
                    act.source.set_gain(gain)
                except Exception as exc:
                    raise HubError("Gain change failed: %s" % exc, 409)
                act.gain_db = gain
            self._remember(act.radio.id, act)
            return self.status()

    def _set_antenna(self, act: ActiveRadio, antenna: str) -> None:
        if act.source.antennas and antenna not in act.source.antennas:
            raise HubError("This radio has no antenna called %r." % antenna)
        try:
            act.source.set_antenna(antenna)
        except Exception as exc:
            raise HubError("Antenna change failed: %s" % exc, 409)
        act.antenna = antenna

    # ----------------------------------------------------- subscriptions
    def fit_check(self, center_hz: float, bandwidth_hz: float) -> Optional[str]:
        act = self.radio
        if act is None or not act.running:
            return "No radio is running. Start one on the SDR Hub page first."
        usable = USABLE_FRACTION * act.sample_rate_hz
        lo = act.center_hz - usable / 2.0
        hi = act.center_hz + usable / 2.0
        if center_hz - bandwidth_hz / 2.0 < lo or center_hz + bandwidth_hz / 2.0 > hi:
            return ("%.4f-%.4f MHz does not fit inside the usable %.4f-%.4f MHz of the running radio."
                    % ((center_hz - bandwidth_hz / 2) / 1e6, (center_hz + bandwidth_hz / 2) / 1e6, lo / 1e6, hi / 1e6))
        return None

    def subscribe(self, client: str, center_hz: float, bandwidth_hz: float, rate_hz: float,
                  fmt: str = "cf32") -> Dict[str, Any]:
        if fmt not in ("cf32", "cs16"):
            raise HubError("format must be cf32 or cs16")
        if center_hz <= 0 or bandwidth_hz <= 0 or rate_hz <= 0:
            raise HubError("center_hz, bandwidth_hz and rate_hz must be positive.")
        with self._lock:
            problem = self.fit_check(center_hz, bandwidth_hz)
            if problem:
                raise HubError(problem, 409)
            act = self.radio
            assert act is not None
            if rate_hz > act.sample_rate_hz:
                raise HubError("rate_hz is higher than the radio sample rate.")
            sid = self._next_slice
            self._next_slice += 1
            sl = Slice(sid, client or "client", center_hz, bandwidth_hz, rate_hz, fmt,
                       act.center_hz, act.sample_rate_hz)
            if bandwidth_hz > 0.9 * sl.rate_hz:
                note = "Slice rate %.0f Hz is a little narrow for %.0f Hz of bandwidth." % (sl.rate_hz, bandwidth_hz)
                self.notice = note
            act.add_slice(sl)
            info = sl.describe()
            info["stream"] = "/api/sdr/v1/stream/%d" % sid
            return info

    def unsubscribe(self, slice_id: int) -> bool:
        with self._lock:
            act = self.radio
            if act is None:
                return False
            return act.remove_slice(slice_id) is not None

    def get_slice(self, slice_id: int) -> Optional[Slice]:
        act = self.radio
        if act is None:
            return None
        return act.slices.get(slice_id)

    # ----------------------------------------------------------- audio
    def open_audio(self, freq_hz: float, mode: str) -> AudioSession:
        mode = mode.lower()
        if mode not in dsp.MODES:
            raise HubError("mode must be one of " + ", ".join(dsp.MODES))
        with self._lock:
            act = self.radio
            if act is None or not act.running:
                raise HubError("No radio is running.", 409)
            usable = USABLE_FRACTION * act.sample_rate_hz
            if abs(freq_hz - act.center_hz) > usable / 2.0:
                raise HubError("That frequency is outside the captured span.", 409)
            if len(act.audio) >= 4:
                raise HubError("Too many listeners at once.", 429)
            a = AudioSession(freq_hz, mode, act.center_hz, act.sample_rate_hz)
            act.add_audio(a)
            return a

    def close_audio(self, a: AudioSession) -> None:
        act = self.radio
        if act is not None:
            act.remove_audio(a)
        else:
            a.stop()

    # ---------------------------------------------------------- status
    def status(self) -> Dict[str, Any]:
        act = self.radio
        out: Dict[str, Any] = {
            "running": bool(act and act.running),
            "notice": self.notice,
            "radio": None,
            "subscribers": [],
            "listeners": 0,
        }
        if act is None:
            return out
        frame = act.spectrum.frame or {}
        out["radio"] = {
            "id": act.radio.id,
            "name": act.radio.name,
            "family": act.radio.family,
            "center_hz": act.center_hz,
            "sample_rate_hz": act.sample_rate_hz,
            "antenna": act.antenna,
            "antennas": act.source.antennas or act.radio.antennas,
            "gain_db": act.gain_db,
            "usable_hz": USABLE_FRACTION * act.sample_rate_hz,
            "noise_db": frame.get("noise_db"),
            "peak_db": frame.get("peak_db"),
            "snr_db": frame.get("snr_db"),
            "uptime_s": round(time.time() - act.started, 1),
            "blocks": act.blocks,
            "samples": act.samples,
            "spectrum_dropped": act.spectrum.blocks_dropped,
            "error": act.error,
        }
        out["running"] = act.running
        out["subscribers"] = [s.describe() for s in list(act.slices.values())]
        out["listeners"] = len(act.audio)
        return out

    def shutdown(self) -> None:
        self.stop_radio()
