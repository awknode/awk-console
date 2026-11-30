"""Tests for awk_studio (tidy/colour/group/review/preflight/undo) and awk_audio, with a fake FL."""
import json
import math
import os
import shutil
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(ROOT, "connector"))
import awk_studio  # noqa: E402
import awk_audio  # noqa: E402


class Err(Exception):
    pass


class FakeFL(object):
    def __init__(self):
        self.tracks = {
            0: dict(name="Master", color="#5F6A73", pan=0.0),
            1: dict(name="Insert 1", color="#5F6A73", pan=0.0),     # fed by Noire -> gets named
            2: dict(name="kick", color="#5F6A73", pan=0.0),
            3: dict(name="snare", color="#5F6A73", pan=0.0),
            4: dict(name="808", color="#5F6A73", pan=0.4),          # panned low end
            5: dict(name="Strings", color="#123456", pan=0.0),      # hand-coloured: keep
            6: dict(name="ALL Drums", color="#5F6A73", pan=0.0),
            7: dict(name="Insert 7", color="#5F6A73", pan=0.0),     # empty
            8: dict(name="Insert 8", color="#5F6A73", pan=0.0),     # empty
        }
        self.routes = {1: {0}, 2: {0}, 3: {0}, 4: {0}, 5: {0}, 6: {0}, 7: {0}, 8: {0}}
        self.chans = {
            0: dict(name="Noire Piano - Awknode", color="#5F6A73", target=1),
            1: dict(name="Kick", color="#5F6A73", target=2),
            2: dict(name="Sampler", color="#5F6A73", target=0),
            3: dict(name="Hat loop", color="#5F6A73", target=0),
        }
        self.plugins = {4: ["Fruity parametric EQ 2"], 5: ["Kontakt"]}
        self.playing = False
        self.peaks = {}
        self.log = []

    def __call__(self, cmd, args=None, timeout=None):
        a = dict(args or {})
        self.log.append((cmd, a))
        if cmd == "batch":
            out = []
            for c in a["cmds"]:
                c = dict(c)
                try:
                    out.append({"ok": True, "result": self(c.pop("cmd"), c)})
                except Err as e:
                    out.append({"ok": False, "error": str(e)})
            return out
        if cmd == "mixer.list":
            return [dict(index=i, vol_db=0.0, muted=False, solo=False, **t) for i, t in self.tracks.items()]
        if cmd == "channels.list":
            return [dict(index=i, muted=False, solo=False, **c) for i, c in self.chans.items()]
        if cmd == "plugins.list":
            return [{"index": a["track"], "slot": s, "name": n}
                    for s, n in enumerate(self.plugins.get(a["track"], []))]
        if cmd == "mixer.routes":
            return {"index": a["track"], "sends_to": [{"index": d} for d in sorted(self.routes.get(a["track"], ()))]}
        if cmd == "transport.status":
            return {"playing": self.playing}
        if cmd == "meters.sample":
            return {"tracks": [{"index": i, "max_db": self.peaks.get(i, -20.0)} for i in a["tracks"]]}
        if cmd == "tempo.get":
            return {"bpm": 150}
        if cmd == "undo.point":
            return {"ok": True}
        if cmd == "mixer.set_name":
            t = self.tracks[a["track"]]; b = t["name"]; t["name"] = a["new_name"]
            return {"index": a["track"], "before": b, "name": t["name"]}
        if cmd in ("mixer.set_color", "channels.set_color"):
            store = self.tracks if cmd.startswith("mixer") else self.chans
            i = a["track"] if cmd.startswith("mixer") else a["channel"]
            b = store[i]["color"]
            store[i]["color"] = ("#%06X" % a["raw"]) if "raw" in a else a["color"]
            return {"index": i, "before": b, "before_raw": int(b[1:], 16), "color": store[i]["color"]}
        if cmd == "channels.set_name":
            c = self.chans[a["channel"]]; b = c["name"]; c["name"] = a["new_name"]
            return {"index": a["channel"], "before": b, "name": c["name"]}
        if cmd == "channels.set_target":
            c = self.chans[a["channel"]]; b = c["target"]; c["target"] = a["track"]
            return {"index": a["channel"], "before": b, "target": a["track"]}
        if cmd == "mixer.set_route":
            s = self.routes.setdefault(a["src"], set())
            (s.add if a["value"] else s.discard)(a["dst"])
            return {"src": a["src"], "dst": a["dst"], "active": bool(a["value"])}
        raise Err("unknown %s" % cmd)


class StudioBase(unittest.TestCase):
    def setUp(self):
        self.fl = FakeFL()
        awk_studio.bind(self.fl, Err)
        self.tmp = tempfile.mkdtemp()
        self._changes = awk_studio.CHANGES
        awk_studio.CHANGES = os.path.join(self.tmp, "changes")

    def tearDown(self):
        awk_studio.CHANGES = self._changes
        shutil.rmtree(self.tmp)

    def writes(self):
        return [c for c, _ in self.fl.log if ".set_" in c]


class TidyTests(StudioBase):
    def test_family(self):
        f = awk_studio.family
        self.assertEqual(f("808 dup"), "808")
        self.assertEqual(f("clap / snare"), "drums")
        self.assertEqual(f("Noire Piano"), "keys")
        self.assertEqual(f("ALL Drums"), "bus")
        self.assertEqual(f("Reverb"), "fx")
        self.assertIsNone(f("Insert 7"))

    def test_dry_run_writes_nothing(self):
        r = awk_studio.tidy({})
        self.assertTrue(r["dry_run"])
        self.assertEqual(self.writes(), [])
        ops = {(p["op"], p["type"], p["index"]) for p in r["plan"]}
        self.assertIn(("rename", "mixer", 1), ops)
        self.assertIn(("color", "mixer", 2), ops)
        self.assertNotIn(("color", "mixer", 5), ops)        # hand-coloured kept
        self.assertNotIn(("color", "mixer", 0), ops)        # master never
        ren = [p for p in r["plan"] if p["op"] == "rename"][0]
        self.assertEqual(ren["to"], "Noire Piano")           # " - Awknode" dropped

    def test_never_renames_named_tracks(self):
        r = awk_studio.tidy({})
        self.assertEqual([p["index"] for p in r["plan"] if p["op"] == "rename"], [1])

    def test_apply_then_undo_restores_exactly(self):
        before_t = json.dumps(self.fl.tracks, sort_keys=True)
        before_c = json.dumps(self.fl.chans, sort_keys=True)
        r = awk_studio.tidy({"apply": True})
        self.assertGreater(r["applied"], 3)
        self.assertEqual(self.fl.tracks[1]["name"], "Noire Piano")
        self.assertEqual(self.fl.tracks[2]["color"], awk_studio.PALETTE["drums"])
        self.assertEqual(self.fl.chans[0]["color"], awk_studio.PALETTE["keys"])
        u = awk_studio.undo({})
        self.assertEqual(u["errors"], [])
        self.assertEqual(json.dumps(self.fl.tracks, sort_keys=True), before_t)
        self.assertEqual(json.dumps(self.fl.chans, sort_keys=True), before_c)
        with self.assertRaises(Err):
            awk_studio.undo({})

    def test_only_subset(self):
        plan = awk_studio.tidy({})["plan"]
        r = awk_studio.tidy({"apply": True, "only": [0]})
        self.assertEqual(r["applied"], 1)
        self.assertEqual(r["plan"], plan[:1])

    def test_color_by_family_name_and_808(self):
        r = awk_studio.color({"color": "blue", "tracks": ["808"]})
        self.assertEqual([p["index"] for p in r["plan"]], [4])
        self.assertEqual(self.fl.tracks[4]["color"], "#1E88E5")
        with self.assertRaises(Err):
            awk_studio.color({"color": "notacolour", "tracks": [1]})

    def test_group_bus_layout_and_undo(self):
        r = awk_studio.group({"tracks": ["drums"], "bus": "ALL Drums"})
        self.assertTrue(r["dry_run"])
        r = awk_studio.group({"tracks": ["drums"], "bus": "ALL Drums", "apply": True})
        self.assertEqual(self.fl.routes[2], {6})
        self.assertEqual(self.fl.routes[3], {6})
        self.assertEqual(self.fl.routes[6], {0})
        awk_studio.undo({})
        self.assertEqual(self.fl.routes[2], {0})
        self.assertEqual(self.fl.routes[3], {0})

    def test_route_channels_uses_free_tracks(self):
        r = awk_studio.route_channels({"apply": True})
        self.assertEqual(self.fl.chans[2]["target"], 7)
        self.assertEqual(self.fl.chans[3]["target"], 8)
        self.assertEqual(self.fl.tracks[8]["name"], "Hat loop")
        self.assertEqual(self.fl.tracks[7]["name"], "Insert 7")   # "Sampler" is a default name
        awk_studio.undo({})
        self.assertEqual(self.fl.chans[3]["target"], 0)
        self.assertEqual(self.fl.tracks[8]["name"], "Insert 8")


class ReviewTests(StudioBase):
    def test_review_stopped_is_read_only(self):
        r = awk_studio.review({})
        self.assertFalse(r["playing"])
        self.assertEqual(self.writes(), [])
        rules = {f["rule"] for f in r["findings"]}
        self.assertIn("low_end_pan", rules)
        self.assertIn("ungrouped", rules)                 # kick + snare straight to master
        self.assertIn("no_eq", rules)                     # Strings has Kontakt, no EQ

    def test_chained_bus_counts_as_grouped(self):
        self.fl.routes[2] = {6}          # kick -> ALL Drums
        self.fl.routes[3] = {2}          # snare -> kick -> ALL Drums
        r = awk_studio.review({})
        self.assertNotIn("ungrouped", {f["rule"] for f in r["findings"]})

    def test_review_playing_flags_clips_and_headroom(self):
        self.fl.playing = True
        self.fl.peaks = {2: 0.8, 0: -1.0, 3: -0.5}
        r = awk_studio.review({"ms": 100})
        rules = [f["rule"] for f in r["findings"]]
        self.assertEqual(rules[0], "clipping")
        self.assertIn("clip_risk", rules)
        self.assertIn("master_headroom", rules)
        fix = [f for f in r["findings"] if f["rule"] == "clipping"][0]["fix"]
        self.assertEqual(fix["args"]["delta_db"], -3.8)

    def test_preflight(self):
        self.fl.playing = True
        r = awk_studio.preflight({"ms": 100})
        self.assertFalse(r["ready"])                       # loose channels on Master
        names = {c["check"]: c["ok"] for c in r["checks"]}
        self.assertTrue(names["nothing soloed"])
        self.assertFalse(names["every channel has its own mixer track"])

    def test_project_review(self):
        r = awk_studio.review_project({})
        self.assertEqual([c["name"] for c in r["channels_straight_to_master"]], ["Sampler", "Hat loop"])
        self.assertGreater(r["tidy_plan_size"], 0)


try:
    import numpy as np
except ImportError:
    np = None


class AudioTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_midi_file(self):
        p = awk_audio.write_midi([{"pitch": 60, "start": 0, "length": 1, "velocity": 0.5},
                                  {"pitch": 64, "start": 1, "length": 0.5}],
                                 os.path.join(self.tmp, "a.mid"), 150)
        with open(p, "rb") as fh:
            b = fh.read()
        self.assertTrue(b.startswith(b"MThd"))
        self.assertIn(b"\x90\x3c\x40", b)
        self.assertIn(bytes([0x51, 3]) + (400000).to_bytes(3, "big"), b)
        self.assertTrue(b.endswith(b"\xff\x2f\x00"))

    def test_notes_paste_bakes_script(self):
        old = awk_audio.MIDI_DIR, awk_audio.PR_SCRIPTS
        awk_audio.MIDI_DIR = os.path.join(self.tmp, "midi")
        awk_audio.PR_SCRIPTS = os.path.join(self.tmp, "pr")
        try:
            r = awk_audio.notes_paste({"notes": [{"pitch": 69, "start": 0, "length": 2, "velocity": 0.7}],
                                       "name": "test/../x"})
            with open(r["script"]) as fh:
                src = fh.read()
            compile(src, "paste", "exec")
            self.assertIn("(69, 0.0, 2.0, 0.7)", src)
            self.assertTrue(os.path.dirname(r["midi"]) == awk_audio.MIDI_DIR)
            with self.assertRaises(awk_audio.AudioError):
                awk_audio.notes_paste({"notes": [{"pitch": 200, "start": 0, "length": 1}]})
        finally:
            awk_audio.MIDI_DIR, awk_audio.PR_SCRIPTS = old

    @unittest.skipIf(np is None, "numpy missing")
    def test_key_tempo_bands_melody(self):
        sr = awk_audio.AUDIO_SR
        bpm = 120.0
        beat = 60.0 / bpm
        seq = [57, 60, 64, 69, 64, 60, 57, 64] * 2       # A minor arpeggio
        y = []
        for p in seq:
            t = np.arange(int(beat * sr)) / sr
            f = 440.0 * 2 ** ((p - 69) / 12.0)
            env = np.exp(-t * 3.0)
            y.append(env * (np.sin(2 * np.pi * f * t) + 0.3 * np.sin(4 * np.pi * f * t)))
        y = np.concatenate(y).astype(np.float32) * 0.5
        k = awk_audio.key(np, y, sr)
        self.assertIn(k["key"], ("A minor", "C major"))
        tb = awk_audio.tempo(np, y, sr)
        self.assertTrue(any(abs(b - bpm) < 3 or abs(b - bpm / 2) < 2 or abs(b - bpm * 1.5) < 3
                            for b in tb), tb)
        notes = awk_audio.melody_notes(np, y, sr)
        got = [n[0] for n in notes if n[2] > 0.1]
        self.assertLess(abs(notes[1][1] - 0.5), 0.05)  # onset timing
        self.assertEqual(got[:4], [57, 60, 64, 69])
        b = awk_audio.bands(np, y, sr)
        self.assertGreater(b["low_mid"] + b["mid"], 50)


if __name__ == "__main__":
    unittest.main()
