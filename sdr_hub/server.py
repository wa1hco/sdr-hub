# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright 2026 Jeff Millar, WA1HCO
"""Small standard-library HTTP server: JSON control API, IQ/audio streams,
waterfall events and the browser page. No web framework needed."""

from __future__ import annotations

import json
import mimetypes
import struct
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, Optional, Tuple
from urllib.parse import parse_qs, urlparse

from . import DEFAULT_PORT, __version__
from .hub import Hub, HubError

STATIC_DIR = Path(__file__).parent / "static"
API = "/api/sdr/v1"


class HubServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, hub: Hub, host: str = "127.0.0.1", port: int = DEFAULT_PORT) -> None:
        self.hub = hub
        super().__init__((host, port), Handler)
        self.port = self.server_address[1]
        self.stopping = threading.Event()

    def shutdown(self) -> None:
        self.stopping.set()
        super().shutdown()


def wav_header(rate: int, channels: int = 1) -> bytes:
    """Header for an endless 16-bit PCM stream (size fields set to the maximum)."""
    byte_rate = rate * channels * 2
    return (b"RIFF" + struct.pack("<I", 0x7FFFFFFF) + b"WAVEfmt " +
            struct.pack("<IHHIIHH", 16, 1, channels, rate, byte_rate, channels * 2, 16) +
            b"data" + struct.pack("<I", 0x7FFFFFFF))


class Handler(BaseHTTPRequestHandler):
    server: HubServer
    protocol_version = "HTTP/1.0"  # streams simply end when the connection closes
    server_version = "SDRHub/" + __version__

    def log_message(self, fmt: str, *args: Any) -> None:  # quiet
        return

    # ------------------------------------------------------------ helpers
    def _host_ok(self) -> bool:
        host = (self.headers.get("Host") or "").lower()
        allowed = {"127.0.0.1:%d" % self.server.port, "localhost:%d" % self.server.port,
                   "127.0.0.1", "localhost", "[::1]:%d" % self.server.port}
        return host in allowed

    def _origin_ok(self) -> bool:
        origin = self.headers.get("Origin")
        if not origin:
            return True
        return origin.lower() in {"http://127.0.0.1:%d" % self.server.port,
                                  "http://localhost:%d" % self.server.port}

    def _send_json(self, obj: Any, status: int = 200) -> None:
        body = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _error(self, status: int, message: str) -> None:
        self._send_json({"ok": False, "error": message}, status)

    def _body(self) -> Dict[str, Any]:
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return {}
        if n > 65536:
            raise HubError("Request too large.", 413)
        try:
            data = json.loads(self.rfile.read(n).decode("utf-8"))
        except ValueError:
            raise HubError("Request body is not valid JSON.")
        if not isinstance(data, dict):
            raise HubError("Request body must be a JSON object.")
        return data

    @staticmethod
    def _num(data: Dict[str, Any], key: str, required: bool = False) -> Optional[float]:
        v = data.get(key)
        if v is None or v == "":
            if required:
                raise HubError("%s is required." % key)
            return None
        try:
            return float(v)
        except (TypeError, ValueError):
            raise HubError("%s must be a number." % key)

    # -------------------------------------------------------------- verbs
    def do_GET(self) -> None:
        if not self._host_ok():
            return self._error(403, "Bad Host header.")
        url = urlparse(self.path)
        path = url.path
        q = {k: v[-1] for k, v in parse_qs(url.query).items()}
        try:
            if path in ("/", "/index.html"):
                return self._static("index.html")
            if path.startswith("/static/"):
                return self._static(path[len("/static/"):])
            if path == "/healthz":
                return self._send_json({"ok": True, "app": "sdr-hub", "version": __version__})
            if path == API + "/inventory":
                if q.get("refresh") in ("1", "true"):
                    running = bool(self.server.hub.radio and self.server.hub.radio.running)
                    self.server.hub.inventory.refresh(enumerate_soapy=not running)
                return self._send_json(self.server.hub.inventory.to_json())
            if path == API + "/status":
                return self._send_json(self.server.hub.status())
            if path == API + "/waterfall":
                return self._waterfall()
            if path == API + "/audio":
                return self._audio(q)
            if path.startswith(API + "/stream/"):
                return self._stream(path.rsplit("/", 1)[-1], q)
            return self._error(404, "Not found.")
        except HubError as exc:
            return self._error(exc.status, str(exc))
        except (BrokenPipeError, ConnectionResetError):
            return

    def do_POST(self) -> None:
        if not self._host_ok() or not self._origin_ok():
            return self._error(403, "Request refused (not from this PC's SDR Hub page).")
        path = urlparse(self.path).path
        hub = self.server.hub
        try:
            data = self._body()
            if path == API + "/inventory/refresh":
                running = bool(hub.radio and hub.radio.running)
                hub.inventory.refresh(enumerate_soapy=not running)
                return self._send_json(hub.inventory.to_json())
            if path == API + "/radio/start":
                gain = self._num(data, "gain_db")
                st = hub.start_radio(
                    str(data.get("radio_id") or ""),
                    self._num(data, "center_hz", True) or 0.0,
                    self._num(data, "sample_rate_hz", True) or 0.0,
                    str(data.get("antenna") or ""),
                    None if data.get("auto_gain") else gain,
                )
                return self._send_json(st)
            if path == API + "/radio/stop":
                return self._send_json(hub.stop_radio())
            if path == API + "/radio/tune":
                return self._send_json(hub.tune(
                    self._num(data, "center_hz"), self._num(data, "sample_rate_hz"),
                    data.get("antenna") if data.get("antenna") else None,
                    self._num(data, "gain_db"), bool(data.get("auto_gain"))))
            if path == API + "/subscribe":
                info = hub.subscribe(
                    str(data.get("client") or "client"),
                    self._num(data, "center_hz", True) or 0.0,
                    self._num(data, "bandwidth_hz", True) or 0.0,
                    self._num(data, "rate_hz", True) or 0.0,
                    str(data.get("format") or "cf32"),
                )
                return self._send_json(info, 201)
            return self._error(404, "Not found.")
        except HubError as exc:
            return self._error(exc.status, str(exc))

    def do_DELETE(self) -> None:
        if not self._host_ok() or not self._origin_ok():
            return self._error(403, "Request refused.")
        path = urlparse(self.path).path
        if path.startswith(API + "/subscribe/"):
            try:
                sid = int(path.rsplit("/", 1)[-1])
            except ValueError:
                return self._error(400, "Bad slice id.")
            if self.server.hub.unsubscribe(sid):
                return self._send_json({"ok": True})
            return self._error(404, "No such slice.")
        return self._error(404, "Not found.")

    # ------------------------------------------------------------ content
    def _static(self, name: str) -> None:
        target = (STATIC_DIR / name).resolve()
        if STATIC_DIR.resolve() not in target.parents or not target.is_file():
            return self._error(404, "Not found.")
        body = target.read_bytes()
        ctype = mimetypes.guess_type(str(target))[0] or "application/octet-stream"
        self.send_response(200)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if ctype.startswith("text/") or "javascript" in ctype else ""))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def _waterfall(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        hub = self.server.hub
        last_no = -1
        last_spec = None
        try:
            while not self.server.stopping.is_set():
                act = hub.radio
                spec = act.spectrum if act is not None and act.running else None
                if spec is not last_spec:
                    last_spec = spec
                    last_no = -1
                if spec is None:
                    self.wfile.write(b": idle\n\n")
                    self.wfile.flush()
                    self.server.stopping.wait(1.0)
                    continue
                frame = spec.wait_frame(last_no, timeout=1.0)
                if frame is None:
                    self.wfile.write(b": keepalive\n\n")
                    self.wfile.flush()
                    continue
                last_no = frame.pop("n")
                self.wfile.write(b"data: " + json.dumps(frame).encode("utf-8") + b"\n\n")
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            return

    def _stream(self, sid_text: str, q: Dict[str, str]) -> None:
        try:
            sid = int(sid_text)
        except ValueError:
            raise HubError("Bad slice id.")
        sl = self.server.hub.get_slice(sid)
        if sl is None:
            raise HubError("No such slice.", 404)
        framed = q.get("framed") in ("1", "true")
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("X-Sample-Rate", repr(sl.rate_hz))
        self.send_header("X-Center-Hz", repr(sl.center_hz))
        self.send_header("X-Sample-Format", sl.fmt)
        self.send_header("X-Framed", "1" if framed else "0")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        from .hub import FRAME_HEADER
        sl.readers += 1
        try:
            while not self.server.stopping.is_set() and not sl.out.closed:
                frame = sl.out.get(timeout=1.0)
                if frame is None:
                    continue
                self.wfile.write(frame if framed else frame[FRAME_HEADER.size:])
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            sl.readers -= 1

    def _audio(self, q: Dict[str, str]) -> None:
        try:
            freq = float(q.get("freq_hz", ""))
        except ValueError:
            raise HubError("freq_hz is required.")
        mode = q.get("mode", "usb")
        sess = self.server.hub.open_audio(freq, mode)
        wav = q.get("format") == "wav"
        rate = int(round(sess.rate_hz))
        self.send_response(200)
        self.send_header("Content-Type", "audio/wav" if wav else "application/octet-stream")
        self.send_header("X-Sample-Rate", repr(sess.rate_hz))
        self.send_header("X-Sample-Format", "s16le")
        self.send_header("X-Channels", "1")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            if wav:
                self.wfile.write(wav_header(rate))
            while not self.server.stopping.is_set() and not sess.out.closed:
                frame = sess.out.get(timeout=1.0)
                if frame is None:
                    continue
                self.wfile.write(frame)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            self.server.hub.close_audio(sess)
