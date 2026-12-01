"""awk_ref: reference library, curve matching, EQ moves, watcher integration (+ one numpy end-to-end)."""
import json
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "connector"))
import awk_ref as R  # noqa: E402
import awk_watch as W  # noqa: E402

try:
    import numpy as np
except ImportError:
    np = None

FCS = [int(round(1000.0 * 2.0 ** (k / 3.0))) for k in range(-16, 13)]


def curve(shape=None, offset=0.0):
    """A flat-ish 'song' curve; shape = {fc: extra dB}."""
    c = {}
    for f in FCS:
        base = -3.0 * (1 if f < 100 else 0) - 0.004 * f ** 0.5 * 10   # gently falling, like music
        c[str(f)] = round(base + offset + (shape or {}).get(f, 0.0), 2)
    return c


def prof(title, genre="", shape=None, offset=0.0, **kw):
    p = {"rel": os.path.join(genre, title + ".wav") if genre else title + ".wav", "title": title, "genre": genre,
         "integrated": -9.0, "lra": 5.0, "short_term_max": -7.0, "true_peak": -0.8, "plr": 8.2, "crest": 12.0,
         "correlation": 0.4, "low_end_correlation": 0.95, "width": -8.0, "tilt": -4.5,
         "curve_db": curve(shape, offset), "width_db": {"bass": -20.0, "mid": -9.0, "air": -6.0}, "duration": 180}
    p.update(kw)
    return p


def boost(lo, hi, db):
    return {f: db for f in FCS if lo <= f <= hi}


class CurveTests(unittest.TestCase):
    def test_level_does_not_count(self):
        d = R.diff_curve(R._curve(prof("a", offset=6.0)), R._curve(prof("b")))
        self.assertTrue(all(abs(v) < 1e-9 for v in d.values()))

    def test_finds_low_end_bump_and_suggests_a_cut(self):
        c = R.compare(prof("mix", shape=boost(63, 160, 4.0)), [prof("r1"), prof("r2"), prof("r3")])
        self.assertTrue(c["moves"])
        m = c["moves"][0]
        self.assertTrue(60 <= m["centre_hz"] <= 160, m)
        self.assertLess(m["eq_db"], -2.0)
        self.assertEqual(m["where"], "low end / kick + 808 body")
        self.assertIn("cut", c["notes"][0])

    def test_refs_that_disagree_widen_the_tolerance(self):
        refs = [prof("r1", shape=boost(5000, 10000, 3.0)), prof("r2", shape=boost(5000, 10000, -3.0)), prof("r3")]
        c = R.compare(prof("mix", shape=boost(5000, 10000, 2.5)), refs)
        self.assertFalse([m for m in c["moves"] if m["centre_hz"] > 4000])

    def test_dynamics_and_width_notes(self):
        mix = prof("mix", plr=5.0, integrated=-7.5, width_db={"bass": -10.0, "mid": -9.0, "air": -6.0},
                   low_end_correlation=0.5)
        c = R.compare(mix, [prof("r1"), prof("r2")], "the drill refs")
        text = " ".join(c["notes"])
        self.assertIn("limited harder", text)
        self.assertIn("louder than the drill refs", text)
        self.assertIn("Stereo bass", text)
        self.assertIn("less mono", text)
        self.assertEqual(c["dynamics"]["plr_db"], -3.2)

    def test_closest_orders_by_distance(self):
        mix = prof("mix", shape=boost(5000, 16000, 3.0))
        near = R.closest(mix, [prof("dark", shape=boost(5000, 16000, -3.0)), prof("bright", shape=boost(5000, 16000, 3.0)),
                               prof("flat")], 2)
        self.assertEqual([p["title"] for _, p in near], ["bright", "flat"])

    def test_svg_renders(self):
        c = R.compare(prof("mix", shape=boost(63, 160, 4.0)), [prof("r1")])
        html = R.render_section({"vs_closest": c, "closest": [{"title": "r1", "genre": "", "distance_db": 1.2}]})
        self.assertIn("<svg", html)
        self.assertIn("Tonal balance", html)


class LibraryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.root = os.path.join(self.tmp, "references")
        for rel in ("drill/a.wav", "drill/b.mp3", "boom bap/c.flac", "loose.wav", "notes.txt", "_old/x.wav"):
            p = os.path.join(self.root, rel)
            os.makedirs(os.path.dirname(p), exist_ok=True)
            open(p, "wb").write(b"1")
        self.calls = []

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def analyze(self, path):
        self.calls.append(path)
        if "b.mp3" in path:
            raise ValueError("cannot decode")
        shape = boost(63, 160, 4.0) if "drill" in path else {}
        return {"loudness": {"integrated": -9.0, "lra": 5.0, "short_term_max": -7.0}, "true_peak_dbtp": -0.8,
                "plr_db": 8.2, "match": {"curve_db": curve(shape), "width_db": {"bass": -20.0}}}

    def lib(self):
        return R.Library(self.root, os.path.join(self.tmp, "cache.json"), analyze=self.analyze)

    def test_scan_analyse_once_and_cache(self):
        lib = self.lib()
        self.assertEqual(len(lib.scan()), 4)                    # txt and _old skipped
        while lib.analyze_next():
            pass
        self.assertEqual(len(self.calls), 4)
        self.assertEqual(sorted(lib.genres()), ["", "boom bap", "drill"])
        self.assertIn("error", lib.cache[os.path.join("drill", "b.mp3")])
        lib2 = self.lib()                                       # restart: nothing re-analysed
        lib2.scan()
        self.assertEqual(lib2.pending(), [])
        self.assertEqual(len(lib2.profiles("drill")), 1)

    def test_changed_file_is_redone_and_removed_file_dropped(self):
        lib = self.lib()
        lib.scan()
        while lib.analyze_next():
            pass
        with open(os.path.join(self.root, "loose.wav"), "ab") as f:
            f.write(b"22")
        os.remove(os.path.join(self.root, "boom bap", "c.flac"))
        lib.scan()
        self.assertEqual(lib.pending(), ["loose.wav"])
        self.assertNotIn("boom bap", lib.genres())

    def test_genre_from_beats_subfolder_else_closest(self):
        lib = self.lib()
        lib.scan()
        while lib.analyze_next():
            pass
        mix = prof("mix")
        beats = os.path.join(self.tmp, "beats")
        g, why = R.pick_genre(mix, lib, os.path.join(beats, "Drill", "x.wav"), [beats])
        self.assertEqual((g, why), ("drill", "beat is in the 'Drill' folder"))
        g, why = R.pick_genre(mix, lib, os.path.join(beats, "x.wav"), [beats])
        self.assertEqual((g, why), ("boom bap", "closest-sounding genre"))   # flat like the mix

    def test_offline_share_is_reported(self):
        lib = R.Library(os.path.join(self.tmp, "missing"), os.path.join(self.tmp, "c.json"), analyze=self.analyze)
        self.assertIsNone(lib.scan())
        self.assertEqual(lib.pending(), [])


class WatcherIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.beats = os.path.join(self.tmp, "beats")
        self.refs = os.path.join(self.tmp, "references")
        os.makedirs(self.beats)
        os.makedirs(os.path.join(self.refs, "drill"))
        open(os.path.join(self.refs, "drill", "ref1.wav"), "wb").write(b"1")
        open(os.path.join(self.refs, "drill", "ref2.wav"), "wb").write(b"1")
        self.t = [1000000.0]

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_export_report_gets_a_reference_section(self):
        def analyze(path):
            shape = boost(63, 160, 5.0) if path.startswith(self.beats) else {}
            return {"loudness": {"integrated": -8.0, "lra": 5.0, "short_term_max": -6.0}, "true_peak_dbtp": -0.5,
                    "plr_db": 7.5, "clip_runs": 0, "warnings": [], "tonal": {},
                    "match": {"curve_db": curve(shape), "width_db": {"bass": -20.0}}}
        cfg = dict(W.DEFAULTS, watch=[self.beats], reports=os.path.join(self.tmp, "out"), notify=False,
                   references=self.refs, reference_seconds=0.0)
        w = W.Watcher(cfg, analyze=analyze, encode_check=lambda m, l: {}, notify=lambda *a: None,
                      log=lambda m: None, clock=lambda: self.t[0])
        w.step()                        # baseline
        while w.ref_tick():             # analyse the two refs
            self.t[0] += 1
        self.assertEqual(len(w.refs.profiles()), 2)
        open(os.path.join(self.beats, "new beat.wav"), "wb").write(b"x")
        w.step()
        self.t[0] += 10
        rep = w.step()[0]
        ref = rep["reference"]
        self.assertEqual(ref["genre"]["name"], "drill")
        self.assertTrue(ref["vs_genre"]["moves"])
        page = open(rep["html"], encoding="utf-8").read()
        self.assertIn("Versus references", page)
        self.assertIn("<svg", page)
        self.assertNotIn("references.json", [r.get("id") for r in w.reports(10)])


@unittest.skipIf(np is None, "numpy missing")
class EndToEndTests(unittest.TestCase):
    def test_real_signal_low_end_boost_is_found(self):
        import awk_master as M
        rate = 44100
        rng = np.random.default_rng(1)
        n = rate * 20
        X = np.fft.rfft(rng.standard_normal((n, 2)), axis=0)
        f = np.fft.rfftfreq(n, 1.0 / rate)
        pink = 1.0 / np.sqrt(np.maximum(f, 20.0))[:, None]
        ref = np.fft.irfft(X * pink, n, axis=0)
        bump = 10 ** (4.0 * np.exp(-0.5 * (np.log2(np.maximum(f, 1.0) / 100.0) / 0.45) ** 2) / 20.0)[:, None]
        mix = np.fft.irfft(X * pink * bump, n, axis=0)
        ref *= 0.25 / np.abs(ref).max()
        mix *= 0.25 / np.abs(mix).max()
        rr = R.compact(M.analyze_samples(ref, rate), "ref.wav", "")
        mr = R.compact(M.analyze_samples(mix, rate), "mix.wav", "")
        self.assertEqual(len(rr["curve_db"]), 29)
        c = R.compare(mr, [rr])
        m = c["moves"][0]
        self.assertTrue(60 <= m["centre_hz"] <= 170, m)
        self.assertLess(m["eq_db"], -2.0)
        self.assertGreater(m["eq_db"], -5.0)


if __name__ == "__main__":
    unittest.main()
