# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright 2026 Jeff Millar, WA1HCO
import socket
import time
import unittest

from sdr_hub import inventory as inv


class FakeKwargs:
    """Looks like a SWIG SoapySDRKwargs: keys() and indexing."""

    def __init__(self, d):
        self._d = d

    def keys(self):
        return list(self._d.keys())

    def __getitem__(self, k):
        return self._d[k]


class InventoryTests(unittest.TestCase):
    def test_simulator_always_present(self):
        i = inv.Inventory({}, use_soapy=False, use_flex=False)
        radios = i.radios()
        self.assertEqual(radios[0].id, "sim:demo")
        self.assertTrue(radios[0].ready)
        self.assertEqual(i.find("sim:demo").family, "sim")
        self.assertIsNone(i.find("nope"))

    def test_kwargs_and_args_string(self):
        d = inv.kwargs_to_dict(FakeKwargs({"driver": "sdrplay", "serial": "24051DC334", "label": "SDRplay Dev0 RSPduo 24051DC334"}))
        self.assertEqual(d["driver"], "sdrplay")
        self.assertEqual(inv.format_args(d), "driver=sdrplay,serial=24051DC334")
        # values containing separators are never put into the argument string
        self.assertEqual(inv.format_args({"driver": "x", "serial": "a,b"}), "driver=x")

    def test_rspduo_entry(self):
        d = {"driver": "sdrplay", "serial": "24051DC334", "label": "SDRplay Dev0 RSPduo 24051DC334"}
        r = inv.soapy_radio_from_kwargs(d)
        self.assertEqual(r.id, "soapy:sdrplay:24051DC334")
        self.assertEqual(r.family, "usb")
        self.assertIn("Tuner 1 50 ohm", r.antennas)
        self.assertIn("Tuner 2 50 ohm", r.antennas)
        self.assertIn("Tuner 1 Hi-Z", r.antennas)
        self.assertEqual(r.args, "driver=sdrplay,serial=24051DC334")

    def test_other_drivers(self):
        b210 = inv.soapy_radio_from_kwargs({"driver": "uhd", "type": "b200", "serial": "31ABCDE", "product": "B210"})
        self.assertEqual(b210.id, "soapy:uhd:31ABCDE")
        self.assertIn("B210", b210.name)
        rtl = inv.soapy_radio_from_kwargs({"driver": "rtlsdr", "serial": "00000001"})
        self.assertEqual(rtl.id, "soapy:rtlsdr:00000001")

    def test_flex_discovery_parse(self):
        payload = (b"\x38\x00\x00\x00junk discovery_protocol_version=3.0.0.2 model=FLEX-8600 "
                   b"serial=1234-5678-9012-3456 version=3.5.9.1 nickname=Shack ip=192.168.1.20 port=4992 status=Available")
        f = inv.parse_flex_discovery(payload)
        self.assertEqual(f["model"], "FLEX-8600")
        r = inv.flex_radio_from_fields(f, "192.168.1.99")
        self.assertEqual(r.id, "flex:1234-5678-9012-3456")
        self.assertEqual(r.address, "192.168.1.20")
        self.assertFalse(r.ready)
        self.assertIsNone(inv.parse_flex_discovery(b"nothing useful"))

    def test_flex_listener_hears_a_broadcast(self):
        port = 49992
        fl = inv.FlexListener(port=port)
        fl.start()
        try:
            msg = b"model=FLEX-6600 serial=0000-1111-2222-3333 nickname=Test ip=10.0.0.5"
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            deadline = time.time() + 3
            while time.time() < deadline and not fl.snapshot():
                s.sendto(msg, ("127.0.0.1", port))
                time.sleep(0.1)
            s.close()
            ids = [r.id for r in fl.snapshot()]
            self.assertIn("flex:0000-1111-2222-3333", ids)
        finally:
            fl.stop()

    def test_kiwi_from_config(self):
        radios = inv.kiwi_radios([{"name": "Kiwi shack", "host": "192.168.1.60"}, {"nohost": 1}])
        self.assertEqual(len(radios), 1)
        self.assertEqual(radios[0].id, "kiwi:192.168.1.60:8073")
        self.assertFalse(radios[0].ready)
        i = inv.Inventory({"kiwi": [{"host": "kiwi.local", "port": 8074}]}, use_soapy=False, use_flex=False)
        self.assertIn("kiwi:kiwi.local:8074", [r.id for r in i.radios()])

    def test_busy_marks_running(self):
        i = inv.Inventory({}, use_soapy=False, use_flex=False)
        i.busy_ids.add("sim:demo")
        self.assertEqual(i.find("sim:demo").state, "running")

    def test_soapy_missing_is_not_an_error(self):
        self.assertIsInstance(inv.discover_soapy(), list)


if __name__ == "__main__":
    unittest.main()
