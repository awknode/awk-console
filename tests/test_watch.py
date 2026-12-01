"""awk_watch: settle, baseline, WAV+MP3 grouping, merge, offline share, failures. stdlib only."""
import json
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "connector"))
import awk_watch as W  # noqa: E402


class Clock(object):
    def __init__(self):
        self.t = 1000000.0

    def __call__(self):
        return self.t


def fake_analyze(path):
    if "broken" in path:
        raise ValueError("cannot decode")
    lossy = path.endswith(".mp3")
    return {"loudness": {"integrated": -9.0, "lra": 5.0}, "true_peak_dbtp": 0.4 if lossy else -0.8,
            "clip_runs": 0, "warnings": ["w1"] if not lossy else [], "file": path}


def fake_encode(m, l):
    return {"lossy_true_peak_dbtp": l["true_peak_dbtp"], "true_peak_rise_db": l["true_peak_dbtp"] - m["true_peak_dbtp"]}


class WatchTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.beats = os.path.join(self.tmp, "beats")
        self.out = os.path.join(self.tmp, "reports")
        os.makedirs(self.beats)
        self.clock = Clock()
        self.notes = []
        self.cfg = dict(W.DEFAULTS, watch=[self.beats], reports=self.out, notify=False)

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def watcher(self):
        return W.Watcher(self.cfg, analyze=fake_analyze, encode_check=fake_encode,
                         notify=lambda *a: self.notes.append(a), log=lambda m: None, clock=self.clock)

    def put(self, name, data=b"x" * 100):
        p = os.path.join(self.beats, name)
        with open(p, "ab") as f:
            f.write(data)
        os.utime(p, (self.clock.t, self.clock.t))
        return p

    def tick(self, w, secs=3.0):
        self.clock.t += secs
        return w.step()

    def test_baseline_leaves_existing_files_alone(self):
        self.put("old song.wav")
        w = self.watcher()
        self.assertEqual(w.step(), [])
        self.assertEqual(self.tick(w, 30), [])
        self.assertEqual(self.notes, [])

    def test_waits_until_writing_stops(self):
        w = self.watcher()
        w.step()  # baseline (empty)
        self.put("new.wav")
        self.assertEqual(self.tick(w), [])
        self.clock.t += 1
        self.put("new.wav")       # still growing
        self.assertEqual(self.tick(w, 3), [])
        self.assertEqual(self.tick(w, 3), [])
        reps = self.tick(w, 4)
        self.assertEqual(len(reps), 1)
        r = reps[0]
        self.assertEqual(r["song"], "new")
        self.assertTrue(os.path.exists(r["html"]))
        self.assertTrue(os.path.exists(os.path.join(self.out, "index.html")))
        self.assertEqual(json.load(open(os.path.join(self.out, "latest.json")))["song"], "new")
        self.assertEqual(len(self.notes), 1)
        self.assertEqual(self.tick(w, 30), [])  # not again

    def test_wav_and_mp3_together_make_one_report(self):
        w = self.watcher()
        w.step()
        self.put("beat.wav")
        self.put("beat.mp3")
        self.tick(w)
        reps = self.tick(w, 10)
        self.assertEqual(len(reps), 1)
        r = reps[0]
        self.assertTrue(r["files"]["master"].endswith(".wav"))
        self.assertIn("mp3", r["encode"])
        self.assertTrue(any("MP3 encode clips" in x for x in r["warnings"]))

    def test_mp3_after_wav_report_merges(self):
        w = self.watcher()
        w.step()
        self.put("song.wav")
        self.tick(w)
        first = self.tick(w, 10)[0]
        self.put("song.mp3")
        self.tick(w, 60)
        second = self.tick(w, 10)[0]
        self.assertEqual(first["id"], second["id"])
        self.assertIn("mp3", second["encode"])
        self.assertEqual(len([f for f in os.listdir(self.out) if f.endswith(".json") and f not in W.NOT_REPORTS]), 1)

    def test_wav_after_mp3_takes_over_the_report(self):
        w = self.watcher()
        w.step()
        self.put("song.mp3")
        self.tick(w)
        first = self.tick(w, 10)[0]
        self.assertTrue(first["files"]["master"].endswith(".mp3"))
        self.put("song.wav")
        self.tick(w, 30)
        second = self.tick(w, 10)[0]
        self.assertEqual(first["id"], second["id"])
        self.assertTrue(second["files"]["master"].endswith(".wav"))
        self.assertIn("mp3", second["encode"])

    def test_broken_file_reports_error_and_moves_on(self):
        w = self.watcher()
        w.step()
        self.put("broken.wav")
        self.tick(w)
        r = self.tick(w, 10)[0]
        self.assertIn("cannot decode", r["error"])
        self.assertEqual(self.tick(w, 30), [])
        self.put("fine.wav")
        self.tick(w)
        self.assertEqual(self.tick(w, 10)[0]["song"], "fine")

    def test_offline_share_does_not_reset_state(self):
        self.put("a.wav")
        w = self.watcher()
        w.step()
        os.rename(self.beats, self.beats + ".off")
        self.assertEqual(self.tick(w), [])
        os.rename(self.beats + ".off", self.beats)
        self.assertEqual(self.tick(w, 30), [])  # a.wav is still known, nothing re-analysed

    def test_restart_remembers_what_was_done(self):
        w = self.watcher()
        w.step()
        self.put("x.wav")
        self.tick(w)
        self.assertEqual(len(self.tick(w, 10)), 1)
        w2 = self.watcher()
        self.assertEqual(w2.step(), [])
        self.assertEqual(self.tick(w2, 30), [])

    def test_ignores_other_files_and_temp_names(self):
        w = self.watcher()
        w.step()
        self.put("notes.txt")
        self.put("~render.wav")
        os.makedirs(os.path.join(self.beats, "_old"))
        with open(os.path.join(self.beats, "_old", "x.wav"), "wb") as f:
            f.write(b"1")
        self.tick(w)
        self.assertEqual(self.tick(w, 30), [])

    def test_subfolders_are_watched(self):
        w = self.watcher()
        w.step()
        os.makedirs(os.path.join(self.beats, "drill"))
        p = os.path.join(self.beats, "drill", "deep.wav")
        with open(p, "wb") as f:
            f.write(b"1")
        self.tick(w)
        self.assertEqual(self.tick(w, 10)[0]["song"], "deep")

    def test_headline(self):
        r = {"analysis": {"loudness": {"integrated": -9.04, "lra": 4.96}, "true_peak_dbtp": -0.81}, "warnings": ["a"]}
        self.assertEqual(W.headline(r), "-9.0 LUFS | -0.8 dBTP | LRA 5.0 | 1 warning")


if __name__ == "__main__":
    unittest.main()
