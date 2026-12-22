# SPDX-License-Identifier: GPL-3.0-or-later
# Copyright 2026 Jeff Millar, WA1HCO
import unittest

import numpy as np

from sdr_hub import dsp
from sdr_hub.capture import SimSource


def tone(fs, f, n, amp=1.0, start=0):
    k = np.arange(start, start + n)
    return (amp * np.exp(2j * np.pi * f * k / fs)).astype(np.complex64)


def peak_hz(x, fs):
    spec = np.abs(np.fft.fftshift(np.fft.fft(x * np.hanning(len(x)))))
    freqs = np.fft.fftshift(np.fft.fftfreq(len(x), 1.0 / fs))
    return freqs[int(np.argmax(spec))], 20 * np.log10(np.max(spec) / (np.sum(np.hanning(len(x)))))


class FactorTests(unittest.TestCase):
    def test_factors(self):
        self.assertEqual(dsp.factor_stages(1), [])
        self.assertEqual(dsp.factor_stages(25), [5, 5])
        self.assertEqual(dsp.factor_stages(50), [10, 5])
        self.assertEqual(dsp.factor_stages(41), [41])
        for d in (10, 26, 100, 104):
            f = dsp.factor_stages(d)
            self.assertEqual(int(np.prod(f)), d)


class SlicerTests(unittest.TestCase):
    fs = 480_000.0

    def test_tone_lands_at_baseband_offset(self):
        sl = dsp.Slicer(self.fs, 50_000.0, 48_000.0)
        self.assertEqual(sl.decim, 10)
        x = tone(self.fs, 53_000.0, 96_000)
        y = sl.process(x)
        self.assertEqual(len(y), 9600)
        f, level = peak_hz(y[1600:9600], sl.rate_hz)  # whole number of cycles, no scalloping loss
        self.assertAlmostEqual(f, 3000.0, delta=60.0)
        self.assertAlmostEqual(level, 0.0, delta=1.0)

    def test_out_of_band_tone_is_rejected(self):
        sl = dsp.Slicer(self.fs, 0.0, 48_000.0)
        wanted = sl.process(tone(self.fs, 5_000.0, 96_000))
        sl2 = dsp.Slicer(self.fs, 0.0, 48_000.0)
        unwanted = sl2.process(tone(self.fs, 31_000.0, 96_000))
        ratio = 20 * np.log10(np.std(wanted[1000:]) / np.std(unwanted[1000:]))
        self.assertGreater(ratio, 50.0)

    def test_blocks_of_any_size_match_one_shot(self):
        n = 50_000
        x = (tone(self.fs, 12_345.0, n) + 0.3 * tone(self.fs, -40_000.0, n)).astype(np.complex64)
        whole = dsp.Slicer(self.fs, 10_000.0, 24_000.0).process(x)
        sl = dsp.Slicer(self.fs, 10_000.0, 24_000.0)
        parts, pos = [], 0
        for size in (1, 7, 1000, 777, 5, 4096, 12345, 1):
            parts.append(sl.process(x[pos:pos + size]))
            pos += size
        parts.append(sl.process(x[pos:]))
        chunked = np.concatenate(parts)
        self.assertEqual(len(chunked), len(whole))
        self.assertLess(float(np.max(np.abs(chunked - whole))), 1e-3)

    def test_rate_is_reported_when_not_a_whole_ratio(self):
        sl = dsp.Slicer(2_000_000.0, 0.0, 192_000.0)
        self.assertEqual(sl.decim, 10)
        self.assertAlmostEqual(sl.rate_hz, 200_000.0)

    def test_passthrough_when_rate_equal(self):
        sl = dsp.Slicer(100_000.0, 0.0, 100_000.0)
        x = tone(100_000.0, 1000.0, 1000)
        self.assertTrue(np.allclose(sl.process(x), x, atol=1e-6))


class SpectrumTests(unittest.TestCase):
    def test_tone_level_and_position(self):
        fs = 1_000_000.0
        an = dsp.SpectrumAnalyzer(nfft=4096, out_bins=1024)
        rng = np.random.default_rng(3)
        n = 65536
        noise = (rng.standard_normal(n) + 1j * rng.standard_normal(n)).astype(np.complex64) * 0.001
        x = tone(fs, 100_000.0, n, amp=0.1) + noise
        for _ in range(3):
            an.add(x)
        res = an.result()
        self.assertIsNotNone(res)
        self.assertEqual(len(res["bins"]), 1024)
        self.assertAlmostEqual(res["peak_db"], -20.0, delta=1.5)
        self.assertAlmostEqual(res["peak_frac"] * fs, 100_000.0, delta=500.0)
        self.assertLess(res["noise_db"], -80.0)
        self.assertIsNone(an.result())


class SimSourceTests(unittest.TestCase):
    def test_cw_signal_appears_where_expected(self):
        src = SimSource(21_050_000.0, 200_000.0, realtime=False)
        src.open()
        x = np.concatenate([src.read(20_000) for _ in range(10)])
        self.assertEqual(x.dtype, np.complex64)
        an = dsp.SpectrumAnalyzer()
        an.add(x, max_segments=40)
        res = an.result()
        self.assertGreater(res["peak_db"] - res["noise_db"], 25.0)
        self.assertAlmostEqual(res["peak_frac"] * 200_000.0, -20_000.0, delta=300.0)


if __name__ == "__main__":
    unittest.main()
