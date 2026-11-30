"""awk_master: BS.1770 loudness, true peak, stereo, WAV reading. Needs numpy."""
import io
import os
import struct
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "connector"))
import awk_master as M  # noqa: E402

try:
    import numpy as np
except ImportError:
    np = None


def wav_bytes(x, rate, code=1, bits=16, extensible=False, streamed=False):
    x = np.asarray(x, dtype=np.float64)
    if x.ndim == 1:
        x = x[:, None]
    ch = x.shape[1]
    if code == 3:
        data = x.astype("<f4" if bits == 32 else "<f8").tobytes()
    elif bits == 16:
        data = np.clip(np.round(x * 32768), -32768, 32767).astype("<i2").tobytes()
    elif bits == 24:
        v = np.clip(np.round(x * 8388608), -8388608, 8388607).astype(np.int32).ravel()
        b = np.stack([v & 255, (v >> 8) & 255, (v >> 16) & 255], 1).astype(np.uint8)
        data = b.tobytes()
    blk = ch * bits // 8
    if extensible:
        fmt = struct.pack("<HHIIHH", 0xFFFE, ch, rate, rate * blk, blk, bits) + struct.pack(
            "<HHI", 22, bits, 3) + struct.pack("<H", code) + M._GUID_TAIL
    else:
        fmt = struct.pack("<HHIIHH", code, ch, rate, rate * blk, blk, bits)
    size = 0xFFFFFFFF if streamed else len(data)
    body = b"WAVE" + b"fmt " + struct.pack("<I", len(fmt)) + fmt + b"data" + struct.pack("<I", size) + data
    return b"RIFF" + struct.pack("<I", len(body) if not streamed else 0xFFFFFFFF) + body


@unittest.skipIf(np is None, "numpy missing")
class LoudnessTests(unittest.TestCase):
    def test_k_weighting_matches_bs1770_table_at_48k(self):
        (b1, a1), (b2, a2) = M.k_weight_coeffs(48000)
        np.testing.assert_allclose(b1, [1.53512485958697, -2.69169618940638, 1.19839281085285], atol=1e-8)
        np.testing.assert_allclose(a1, [1.0, -1.69065929318241, 0.73248077421585], atol=1e-8)
        np.testing.assert_allclose(a2, [1.0, -1.99004745483398, 0.99007225036621], atol=1e-8)

    def sine(self, rate, db, secs=10, f=1000.0):
        t = np.arange(int(rate * secs)) / float(rate)
        s = 10 ** (db / 20.0) * np.sin(2 * np.pi * f * t)
        return np.stack([s, s], 1)

    def test_ebu_1k_sine(self):
        for rate in (44100, 48000, 96000):
            r = M.analyze_samples(self.sine(rate, -23.0, 8), rate)
            self.assertAlmostEqual(r["loudness"]["integrated"], -23.0, delta=0.1, msg=rate)

    def test_gating_ignores_silence(self):
        x = np.concatenate([self.sine(48000, -20.0, 6), np.zeros((48000 * 6, 2))])
        # blocks straddling the tone/silence edge still pass the gates (BS.1770), so ~-20.1
        self.assertAlmostEqual(M.analyze_samples(x, 48000)["loudness"]["integrated"], -20.0, delta=0.2)

    def test_true_peak_between_samples(self):
        n = np.arange(48000 * 3)
        s = 0.5 * np.sin(2 * np.pi * n / 4 + np.pi / 4)   # samples hit 0.354, real peak 0.5
        r = M.analyze_samples(np.stack([s, s], 1), 48000)
        self.assertAlmostEqual(r["sample_peak_dbfs"], -9.03, delta=0.05)
        self.assertAlmostEqual(r["true_peak_dbtp"], -6.02, delta=0.15)

    def test_lra_of_two_levels(self):
        x = np.concatenate([self.sine(48000, -30.0, 20), self.sine(48000, -20.0, 20)])
        lra = M.analyze_samples(x, 48000)["loudness"]["lra"]
        self.assertAlmostEqual(lra, 10.0, delta=0.6)

    def test_stereo_mono_cases(self):
        rng = np.random.default_rng(0)
        a, b = rng.standard_normal(48000 * 6) * 0.1, rng.standard_normal(48000 * 6) * 0.1
        same = M.analyze_samples(np.stack([a, a], 1), 48000)["stereo"]
        self.assertAlmostEqual(same["correlation"], 1.0, places=2)
        self.assertAlmostEqual(same["mono_loss_lu"], 0.0, delta=0.05)
        unc = M.analyze_samples(np.stack([a, b], 1), 48000)["stereo"]
        self.assertAlmostEqual(unc["mono_loss_lu"], 3.0, delta=0.3)
        inv = M.analyze_samples(np.stack([a, -a], 1), 48000)
        self.assertAlmostEqual(inv["stereo"]["correlation"], -1.0, places=2)
        self.assertTrue(any("mono" in w for w in inv["warnings"]))

    def test_clipping_and_hot_peak_warn(self):
        x = self.sine(48000, -6.0, 6)
        x[1000:1010] = 1.0
        r = M.analyze_samples(x, 48000)
        self.assertGreaterEqual(r["clip_runs"], 1)
        self.assertTrue(any("true peak" in w for w in r["warnings"]))

    def test_silent_file(self):
        r = M.analyze_samples(np.zeros((48000 * 3, 2)), 48000)
        self.assertIsNone(r["loudness"]["integrated"])
        self.assertTrue(any("silent" in w for w in r["warnings"]))

    def test_streaming_math(self):
        s = M.streaming(-8.0, -0.2)
        self.assertEqual(s["Spotify"]["change_db"], -6.0)
        self.assertEqual(s["Apple Music"]["change_db"], -8.0)
        q = M.streaming(-18.0, -4.0)
        self.assertEqual(q["Spotify"]["change_db"], 3.0)   # only up to -1 dBTP
        self.assertEqual(q["YouTube"]["change_db"], 0.0)   # never turns up

    def test_compare_signs(self):
        quiet = M.analyze_samples(self.sine(48000, -20.0, 6), 48000)
        loud = M.analyze_samples(self.sine(48000, -10.0, 6), 48000)
        self.assertAlmostEqual(M.compare(loud, quiet)["integrated_lu"], 10.0, delta=0.2)


@unittest.skipIf(np is None, "numpy missing")
class WavTests(unittest.TestCase):
    def roundtrip(self, **kw):
        rng = np.random.default_rng(3)
        x = rng.uniform(-0.9, 0.9, (4800, 2))
        y, rate, fmt = M._read_wav_stream(np, io.BytesIO(wav_bytes(x, 44100, **kw)))
        self.assertEqual(rate, 44100)
        self.assertEqual(y.shape, x.shape)
        return x, y, fmt

    def test_pcm16_pcm24_float32(self):
        x, y, fmt = self.roundtrip(bits=16)
        self.assertEqual(fmt, "pcm16")
        np.testing.assert_allclose(x, y, atol=1.0 / 32768)
        x, y, _ = self.roundtrip(bits=24)
        np.testing.assert_allclose(x, y, atol=1.0 / 8388608 * 1.01)
        x, y, fmt = self.roundtrip(code=3, bits=32)
        self.assertEqual(fmt, "float32")
        np.testing.assert_allclose(x, y, atol=1e-6)

    def test_extensible_and_streamed_header(self):
        x, y, fmt = self.roundtrip(code=3, bits=32, extensible=True, streamed=True)
        self.assertEqual(fmt, "float32")
        np.testing.assert_allclose(x, y, atol=1e-6)

    def test_file_path(self):
        d = tempfile.mkdtemp()
        p = os.path.join(d, "t.wav")
        t = np.arange(48000 * 5) / 48000.0
        s = 10 ** (-14 / 20.0) * np.sin(2 * np.pi * 1000 * t)
        with open(p, "wb") as f:
            f.write(wav_bytes(np.stack([s, s], 1), 48000, bits=24))
        r = M.analyze_file(p)
        self.assertAlmostEqual(r["loudness"]["integrated"], -14.0, delta=0.1)
        self.assertEqual(r["format"], "pcm24")
        os.remove(p)
        os.rmdir(d)


if __name__ == "__main__":
    unittest.main()
