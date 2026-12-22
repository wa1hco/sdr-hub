# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright 2026 Jeff Millar, WA1HCO
import http.client
import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

import numpy as np

from sdr_hub import config as cfg
from sdr_hub import wshub
from sdr_hub.client import SdrHubClient, SdrHubError
from sdr_hub.hub import Hub
from sdr_hub.inventory import Inventory
from sdr_hub.server import HubServer

CENTER = 7_030_000
RATE = 500_000


def call(port, method, path, body=None, headers=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    data = json.dumps(body).encode() if body is not None else None
    h = {"Content-Type": "application/json"} if data else {}
    h.update(headers or {})
    conn.request(method, path, body=data, headers=h)
    resp = conn.getresponse()
    raw = resp.read()
    conn.close()
    try:
        return resp.status, json.loads(raw.decode())
    except ValueError:
        return resp.status, raw


class ServerCase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        config = dict(cfg.DEFAULTS)
        inventory = Inventory(config, use_soapy=False, use_flex=False)
        cls.hub = Hub(inventory, config)
        cls.server = HubServer(cls.hub, port=0)
        cls.port = cls.server.port
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.hub.shutdown()
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.hub.stop_radio()

    def start(self):
        return call(self.port, "POST", "/api/sdr/v1/radio/start", {
            "radio_id": "sim:demo", "center_hz": CENTER, "sample_rate_hz": RATE, "auto_gain": True})

    def test_basics_and_inventory(self):
        st, body = call(self.port, "GET", "/healthz")
        self.assertEqual(st, 200)
        self.assertEqual(body["app"], "sdr-hub")
        st, body = call(self.port, "GET", "/api/sdr/v1/inventory")
        self.assertEqual(st, 200)
        self.assertIn("sim:demo", [r["id"] for r in body["radios"]])
        st, body = call(self.port, "GET", "/api/sdr/v1/status")
        self.assertFalse(body["running"])
        st, page = call(self.port, "GET", "/")
        self.assertEqual(st, 200)
        self.assertIn(b"SDR Hub", page)
        st, _ = call(self.port, "GET", "/static/app.js")
        self.assertEqual(st, 200)
        st, _ = call(self.port, "GET", "/static/../server.py")
        self.assertEqual(st, 404)

    def test_host_and_origin_are_checked(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.putrequest("GET", "/api/sdr/v1/status", skip_host=True)
        conn.putheader("Host", "evil.example.com")
        conn.endheaders()
        self.assertEqual(conn.getresponse().status, 403)
        st, _ = call(self.port, "POST", "/api/sdr/v1/radio/stop", {}, {"Origin": "http://evil.example.com"})
        self.assertEqual(st, 403)

    def test_start_status_tune_stop(self):
        st, body = self.start()
        self.assertEqual(st, 200, body)
        self.assertTrue(body["running"])
        self.assertEqual(body["radio"]["center_hz"], CENTER)
        st, body = self.start()
        self.assertEqual(st, 409)
        st, body = call(self.port, "POST", "/api/sdr/v1/radio/tune", {"center_hz": CENTER + 10_000})
        self.assertEqual(st, 200, body)
        self.assertEqual(body["radio"]["center_hz"], CENTER + 10_000)
        st, body = call(self.port, "POST", "/api/sdr/v1/radio/tune", {"gain_db": 25})
        self.assertEqual(st, 200)
        self.assertEqual(body["radio"]["gain_db"], 25)
        st, body = call(self.port, "POST", "/api/sdr/v1/radio/tune", {"center_hz": CENTER, "sample_rate_hz": 1_000_000})
        self.assertEqual(st, 200, body)
        self.assertEqual(body["radio"]["sample_rate_hz"], 1_000_000)
        st, body = call(self.port, "POST", "/api/sdr/v1/radio/stop", {})
        self.assertFalse(body["running"])

    def test_bad_requests(self):
        st, body = call(self.port, "POST", "/api/sdr/v1/radio/start", {"radio_id": "nope", "center_hz": 1, "sample_rate_hz": 1})
        self.assertEqual(st, 404)
        st, body = call(self.port, "POST", "/api/sdr/v1/radio/start", {"radio_id": "sim:demo"})
        self.assertEqual(st, 400)
        st, body = call(self.port, "POST", "/api/sdr/v1/subscribe", {"client": "x", "center_hz": CENTER, "bandwidth_hz": 1000, "rate_hz": 10000})
        self.assertEqual(st, 409)  # no radio running
        st, body = call(self.port, "DELETE", "/api/sdr/v1/subscribe/999")
        self.assertEqual(st, 404)

    def test_subscribe_fit_stream_and_lock(self):
        self.start()
        st, body = call(self.port, "POST", "/api/sdr/v1/subscribe", {
            "client": "far", "center_hz": CENTER + 400_000, "bandwidth_hz": 20_000, "rate_hz": 20_000})
        self.assertEqual(st, 409)
        self.assertIn("fit", body["error"])
        client = SdrHubClient("http://127.0.0.1:%d" % self.port)
        self.assertTrue(client.available())
        with client.subscribe("CW-Skim test", center_hz=CENTER, bandwidth_hz=10_000, rate_hz=10_000) as sub:
            self.assertAlmostEqual(sub.rate_hz, 10_000.0)
            st, status = call(self.port, "GET", "/api/sdr/v1/status")
            self.assertEqual([s["client"] for s in status["subscribers"]], ["CW-Skim test"])
            st, body = call(self.port, "POST", "/api/sdr/v1/radio/tune", {"center_hz": CENTER + 1000})
            self.assertEqual(st, 409)
            got = []
            for meta, iq in sub.frames():
                got.append(iq)
                self.assertEqual(iq.dtype, np.complex64)
                if sum(len(g) for g in got) >= 5000:
                    break
            x = np.concatenate(got)
            self.assertGreater(float(np.mean(np.abs(x) ** 2)), 0.0)
            self.assertGreater(len(x), 4000)
        deadline = time.time() + 2
        while time.time() < deadline and self.hub.status()["subscribers"]:
            time.sleep(0.05)
        self.assertEqual(self.hub.status()["subscribers"], [])

    def test_raw_stream_and_cs16(self):
        self.start()
        st, info = call(self.port, "POST", "/api/sdr/v1/subscribe", {
            "client": "raw", "center_hz": CENTER, "bandwidth_hz": 10_000, "rate_hz": 10_000, "format": "cs16"})
        self.assertEqual(st, 201)
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", info["stream"])
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        self.assertEqual(resp.getheader("X-Sample-Format"), "cs16")
        data = resp.read(4000)
        self.assertEqual(len(data), 4000)
        conn.close()
        st, _ = call(self.port, "DELETE", "/api/sdr/v1/subscribe/%d" % info["slice_id"])
        self.assertEqual(st, 200)

    def test_waterfall_events(self):
        self.start()
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", "/api/sdr/v1/waterfall")
        resp = conn.getresponse()
        self.assertEqual(resp.getheader("Content-Type"), "text/event-stream")
        frame = None
        deadline = time.time() + 8
        while time.time() < deadline and frame is None:
            line = resp.fp.readline().decode()
            if line.startswith("data: "):
                frame = json.loads(line[6:])
        conn.close()
        self.assertIsNotNone(frame)
        self.assertEqual(len(frame["bins"]), 1024)
        self.assertEqual(frame["center_hz"], CENTER)
        self.assertEqual(frame["sample_rate_hz"], RATE)
        self.assertGreater(frame["snr_db"], 10.0)
        for key in ("noise_db", "peak_db", "peak_hz", "t"):
            self.assertIn(key, frame)

    def test_audio_stream(self):
        self.start()
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", "/api/sdr/v1/audio?freq_hz=%d&mode=cw" % CENTER)
        resp = conn.getresponse()
        self.assertEqual(resp.status, 200)
        rate = float(resp.getheader("X-Sample-Rate"))
        self.assertTrue(40_000 < rate < 60_000)
        data = resp.read(8000)
        self.assertEqual(len(data), 8000)
        pcm = np.frombuffer(data, dtype="<i2")
        self.assertGreater(int(np.max(np.abs(pcm))), 100)
        conn.close()
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("GET", "/api/sdr/v1/audio?freq_hz=%d&mode=usb&format=wav" % CENTER)
        resp = conn.getresponse()
        self.assertEqual(resp.read(4), b"RIFF")
        conn.close()
        st, body = call(self.port, "GET", "/api/sdr/v1/audio?freq_hz=9000000&mode=usb")
        self.assertEqual(st, 409)
        st, body = call(self.port, "GET", "/api/sdr/v1/audio?freq_hz=%d&mode=rtty" % CENTER)
        self.assertEqual(st, 400)

    def test_client_errors(self):
        client = SdrHubClient("http://127.0.0.1:1")
        self.assertFalse(client.available())
        with self.assertRaises(SdrHubError):
            client.status()


class Capture(BaseHTTPRequestHandler):
    posts = []

    def do_POST(self):
        n = int(self.headers.get("Content-Length", 0))
        Capture.posts.append((self.path, json.loads(self.rfile.read(n))))
        body = b'{"ok": true}'
        self.send_response(200)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


class HeartbeatTests(unittest.TestCase):
    def test_heartbeat_payload(self):
        beat = wshub.build_heartbeat("http://127.0.0.1:8789/", {"running": False}, 1)
        self.assertEqual(beat["name"], "SDR Hub")
        self.assertEqual(beat["kind"], "sdr")
        self.assertEqual(beat["ui_url"], "http://127.0.0.1:8789/")
        self.assertNotIn("spans", beat)
        status = {"running": True, "radio": {"name": "RSPduo", "antenna": "Tuner 1 50 ohm",
                                              "center_hz": 7_050_000, "usable_hz": 1_600_000}}
        beat = wshub.build_heartbeat("http://127.0.0.1:8789/", status, 2)
        self.assertEqual(beat["spans"], [{"lo_hz": 6_250_000, "hi_hz": 7_850_000}])
        self.assertEqual(beat["receiver"], "RSPduo")
        self.assertEqual(beat["antenna"], "Tuner 1 50 ohm")

    def test_posts_to_ws_hub_and_ignores_no_server(self):
        srv = HTTPServer(("127.0.0.1", 0), Capture)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            hb = wshub.HeartbeatThread("http://127.0.0.1:%d" % srv.server_address[1],
                                       "http://127.0.0.1:8789/", lambda: {"running": False})
            self.assertTrue(hb.beat())
            path, body = Capture.posts[-1]
            self.assertEqual(path, "/api/skim/v1/events")
            self.assertEqual(body["v"], 1)
            self.assertTrue(body["source_id"].startswith("sdr-hub-"))
            self.assertEqual(body["events"][0]["type"], "heartbeat")
            self.assertEqual(body["events"][0]["ui_url"], "http://127.0.0.1:8789/")
        finally:
            srv.shutdown()
            srv.server_close()
        quiet = wshub.HeartbeatThread("http://127.0.0.1:1", "http://127.0.0.1:8789/", lambda: {})
        self.assertFalse(quiet.beat())


if __name__ == "__main__":
    unittest.main()
