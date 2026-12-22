# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright 2026 Jeff Millar, WA1HCO
import unittest

import numpy as np

from sdr_hub import dsp

FS = 48_000.0


def dominant(audio, fs=FS, skip=0.3):
    a = audio[int(skip * fs):]
    spec = np.abs(np.fft.rfft(a * np.hanning(len(a))))
    return np.fft.rfftfreq(len(a), 1.0 / fs)[int(np.argmax(spec))], float(np.max(spec))


def run(mode, iq, block=2400):
    d = dsp.Demodulator(mode, FS)
    out = [d.process(iq[i:i + block]) for i in range(0, len(iq), block)]
    return np.concatenate(out)


def t(n):
    return np.arange(n) / FS


class DemodTests(unittest.TestCase):
    n = int(FS * 2)

    def test_am(self):
        k = t(self.n)
        iq = ((1 + 0.5 * np.sin(2 * np.pi * 1000 * k)) * 0.1).astype(np.complex64)
        f, _ = dominant(run("am", iq))
        self.assertAlmostEqual(f, 1000.0, delta=15.0)

    def test_nfm(self):
        k = t(self.n)
        phase = 2 * np.pi * np.cumsum(3000.0 * np.sin(2 * np.pi * 1000 * k)) / FS
        iq = (0.1 * np.exp(1j * phase)).astype(np.complex64)
        f, _ = dominant(run("nfm", iq))
        self.assertAlmostEqual(f, 1000.0, delta=15.0)

    def test_usb_wanted_and_opposite_sideband(self):
        k = t(self.n)
        up = (0.1 * np.exp(2j * np.pi * 1000 * k)).astype(np.complex64)
        dn = (0.1 * np.exp(-2j * np.pi * 1000 * k)).astype(np.complex64)
        f, wanted = dominant(run("usb", up))
        self.assertAlmostEqual(f, 1000.0, delta=15.0)
        d = dsp.Demodulator("usb", FS)
        raw_up = np.abs(np.fft.fft(d.process(up)[4000:]))
        d = dsp.Demodulator("usb", FS)
        raw_dn = np.abs(np.fft.fft(d.process(dn)[4000:]))
        self.assertGreater(20 * np.log10(raw_up.max() / raw_dn.max()), 30.0)

    def test_lsb(self):
        k = t(self.n)
        dn = (0.1 * np.exp(-2j * np.pi * 1200 * k)).astype(np.complex64)
        f, _ = dominant(run("lsb", dn))
        self.assertAlmostEqual(f, 1200.0, delta=15.0)

    def test_cw_pitch(self):
        k = t(self.n)
        iq = (0.1 * np.exp(2j * np.pi * dsp.CW_PITCH_HZ * k)).astype(np.complex64)
        f, _ = dominant(run("cw", iq))
        self.assertAlmostEqual(f, dsp.CW_PITCH_HZ, delta=15.0)

    def test_plan_and_pcm(self):
        self.assertEqual(dsp.mode_plan("usb")[0], 0.0)
        self.assertEqual(dsp.mode_plan("cw")[0], -dsp.CW_PITCH_HZ)
        with self.assertRaises(ValueError):
            dsp.mode_plan("rtty")
        pcm = dsp.to_pcm16(np.array([0.0, 1.0, -1.0, 2.0], dtype=np.float32))
        self.assertEqual(len(pcm), 8)
        self.assertEqual(np.frombuffer(pcm, dtype="<i2").tolist(), [0, 32767, -32767, 32767])

    def test_silence_is_safe(self):
        d = dsp.Demodulator("usb", FS)
        out = d.process(np.zeros(2400, dtype=np.complex64))
        self.assertEqual(len(out), 2400)
        self.assertTrue(np.all(np.isfinite(out)))


if __name__ == "__main__":
    unittest.main()
