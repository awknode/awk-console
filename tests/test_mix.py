"""awk_mix (snapshots, A/B match, gain staging) against a fake FL, and the FL-side A/B toggle."""
import json
import os
import shutil
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
sys.path.insert(0, os.path.join(ROOT, "connector"))
sys.path.insert(0, HERE)
import awk_mix  # noqa: E402
from test_console import Base  # noqa: E402


class Err(Exception):
    pass


class FakeFL(object):
    """Just enough FL for snapshots/A-B/gain staging: values move when set."""

    def __init__(self):
        self.tracks = {0: dict(name="Master", vol_norm=0.8, vol_db=0.0, pan=0.0, muted=False),
                       1: dict(name="Kick", vol_norm=0.8, vol_db=0.0, pan=0.0, muted=False),
                       2: dict(name="Drums", vol_norm=0.7, vol_db=-2.0, pan=0.0, muted=False),
                       3: dict(name="Insert 3", vol_norm=0.8, vol_db=0.0, pan=0.0, muted=False)}
        self.chans = {0: dict(name="Kick", vol_norm=0.78, vol_db=0.0, muted=False, target=1)}
        self.routes = {1: [2], 2: [0], 3: [0]}
        self.plugins = {2: [{"name": "Ember", "params": [["Input", 0.5], ["Saturation", 0.27], ["Auto Gain", 1.0],
                                                         ["Bypass", 0.0]]}],
                        1: [{"name": "Kontakt", "params": [["p%d" % i, 0.5] for i in range(600)]}]}
        self.peak = {0: -3.0, 1: -2.0, 2: -1.0}
        self.playing = True
        self.offsets = {}
        self.log = []
        self.undo_points = 0

    def _p(self, a):
        return self.plugins[a["index"]][a.get("slot", -1)]

    def __call__(self, cmd, args=None, timeout=None):
        a = dict(args or {})
        self.log.append((cmd, a))
        if cmd == "batch":
            out = []
            for c in a["cmds"]:
                c = dict(c)
                try:
                    out.append({"ok": True, "result": self(c.pop("cmd"), c)})
                except (Err, KeyError, IndexError) as e:
                    out.append({"ok": False, "error": str(e)})
            return out
        if cmd == "info":
            return {"project_title": "big song", "window_title": "big song.flp - FL Studio"}
        if cmd == "mixer.list":
            return [dict(index=i, **t) for i, t in sorted(self.tracks.items())]
        if cmd == "channels.list":
            return [dict(index=i, **c) for i, c in sorted(self.chans.items())]
        if cmd == "plugins.list":
            return [{"index": a["track"], "slot": s, "name": p["name"]} for s, p in enumerate(self.plugins.get(a["track"], []))]
        if cmd == "mixer.routes":
            return {"index": a["track"], "sends_to": [{"index": d} for d in self.routes.get(a["track"], [])]}
        if cmd == "plugins.params":
            pr = self._p(a)["params"]
            lim = a.get("limit", len(pr))
            return {"count": 4240, "named_count": len(pr), "params": [{"param": i, "name": n, "value": v, "value_str": "%.2f" % v}
                                                 for i, (n, v) in enumerate(pr[:lim])]}
        if cmd == "plugins.set_param":
            self._p(a)["params"][a["param"]][1] = a["value"]
            return {"value": a["value"]}
        if cmd == "plugins.find_param":
            pr = self._p(a)["params"]
            return {"matches": [{"param": i, "name": n, "value": v, "value_str": "On" if v >= 0.5 else "Off"}
                                for i, (n, v) in enumerate(pr) if a["query"] in n.lower()]}
        if cmd == "mixer.set_volume":
            t = self.tracks[a["track"]]
            if "delta_db" in a:
                t["vol_db"] += a["delta_db"]
            else:
                t["vol_norm"] = a["value"]
            return t
        if cmd == "mixer.set_pan":
            self.tracks[a["track"]]["pan"] = a["value"]
            return {}
        if cmd == "mixer.mute":
            self.tracks[a["track"]]["muted"] = bool(a["value"])
            return {}
        if cmd == "channels.set_volume":
            c = self.chans[a["channel"]]
            if "delta_db" in a:
                c["vol_db"] += a["delta_db"]
            else:
                c["vol_norm"] = a["value"]
            return c
        if cmd == "channels.mute":
            self.chans[a["channel"]]["muted"] = bool(a["value"])
            return {}
        if cmd == "undo.point":
            self.undo_points += 1
            return {}
        if cmd == "transport.status":
            return {"playing": self.playing}
        if cmd == "meters.sample":
            out = []
            for i in a["tracks"]:
                pk = self.peak.get(i, -100.0)
                if i == 2 and self.plugins[2][0]["params"][3][1] >= 0.5:
                    pk -= 2.5   # Ember bypassed: 2.5 dB quieter
                out.append({"index": i, "max_db": pk, "avg_db": pk - 6.0})
            return {"playing": self.playing, "tracks": out}
        if cmd == "ab.state":
            pr = self._p(a)["params"]
            bp = next((i for i, (n, _) in enumerate(pr) if n.lower() == "bypass"), -1)
            return {"plugin": self._p(a)["name"], "bypass_param": bp, "bypassed": bp >= 0 and pr[bp][1] >= 0.5}
        if cmd == "ab.set_offset":
            key = "%d:%d" % (a["index"], a.get("slot", -1))
            if a.get("db") is None:
                self.offsets.pop(key, None)
            else:
                self.offsets[key] = a["db"]
            return {"offsets": self.offsets}
        raise Err("unknown %s" % cmd)


class MixBase(unittest.TestCase):
    def setUp(self):
        self.fl = FakeFL()
        awk_mix.bind(self.fl, Err)
        self.tmp = tempfile.mkdtemp()
        self._dir = awk_mix.SNAP_DIR
        awk_mix.SNAP_DIR = self.tmp
        self._rep = awk_mix.REPORT_DIR
        awk_mix.REPORT_DIR = os.path.join(self.tmp, "reports")

    def tearDown(self):
        awk_mix.SNAP_DIR = self._dir
        awk_mix.REPORT_DIR = self._rep
        shutil.rmtree(self.tmp)


class SnapshotTests(MixBase):
    def test_save_captures_used_tracks_and_awk_plugins(self):
        r = awk_mix.snap_save({"name": "rough 1"})
        self.assertEqual(r["project"], "big song")
        snap = json.load(open(r["file"]))
        self.assertEqual(sorted(t["index"] for t in snap["mixer"]), [0, 1, 2])   # Insert 3 unused
        self.assertEqual([p["name"] for p in snap["plugins"]], ["Ember"])        # Kontakt not in "awk" mode
        with self.assertRaises(Err):
            awk_mix.snap_save({"name": "rough 1"})                                   # no silent overwrite

    def test_all_mode_skips_huge_plugins(self):
        r = awk_mix.snap_save({"name": "all", "plugins": "all"})
        self.assertEqual([s["name"] for s in r["skipped"]], ["Kontakt"])

    def test_diff_and_recall_round_trip(self):
        awk_mix.snap_save({"name": "A"})
        self.fl.tracks[1]["vol_norm"] = 0.6
        self.fl.tracks[2]["pan"] = 0.3
        self.fl.plugins[2][0]["params"][1][1] = 0.6       # Ember saturation up
        self.fl.chans[0]["muted"] = True
        d = awk_mix.snap_diff({"a": "A"})
        self.assertEqual(d["changes"], 4)
        dry = awk_mix.snap_recall({"name": "A"})
        self.assertTrue(dry["dry_run"])
        self.assertEqual(self.fl.tracks[1]["vol_norm"], 0.6)                       # dry run touched nothing
        r = awk_mix.snap_recall({"name": "A", "apply": True})
        self.assertEqual(r["applied"], 4)
        self.assertEqual(self.fl.undo_points, 1)                                   # one undo group
        self.assertEqual(self.fl.tracks[1]["vol_norm"], 0.8)
        self.assertEqual(self.fl.tracks[2]["pan"], 0.0)
        self.assertEqual(self.fl.plugins[2][0]["params"][1][1], 0.27)
        self.assertEqual(awk_mix.snap_diff({"a": "A"})["changes"], 0)

    def test_routes_only_when_asked(self):
        awk_mix.snap_save({"name": "A"})
        self.fl.routes[1] = [0]
        r = awk_mix.snap_recall({"name": "A"})
        self.assertEqual(r["changes"], 0)
        self.assertEqual(awk_mix.snap_recall({"name": "A", "parts": ["routes"]})["changes"], 2)

    def test_moved_plugin_is_reported_not_written(self):
        awk_mix.snap_save({"name": "A"})
        self.fl.plugins[2][0]["name"] = "Kiln"
        r = awk_mix.snap_recall({"name": "A", "apply": True})
        self.assertTrue(any("different plugin" in n for n in r["notes"]))
        self.assertFalse(any(c == "plugins.set_param" for c, _ in self.fl.log))

    def test_flip_alternates(self):
        awk_mix.snap_save({"name": "A"})
        self.fl.tracks[1]["vol_norm"] = 0.5
        awk_mix.snap_save({"name": "B"})
        self.assertEqual(awk_mix.snap_flip({"a": "A", "b": "B"})["snapshot"], "A")
        self.assertEqual(self.fl.tracks[1]["vol_norm"], 0.8)
        self.assertEqual(awk_mix.snap_flip({"a": "A", "b": "B"})["snapshot"], "B")
        self.assertEqual(self.fl.tracks[1]["vol_norm"], 0.5)
        self.assertEqual(awk_mix.snap_list({})["last_recalled"], "B")


class AbMatchTests(MixBase):
    def test_measures_and_stores_offset_then_restores_bypass(self):
        r = awk_mix.ab_match({"track": "Drums", "plugin": "ember", "ms": 100})
        self.assertAlmostEqual(r["offset_db"], 2.5)
        self.assertTrue(r["auto_gain_on"])
        self.assertEqual(self.fl.offsets, {"2:0": 2.5})
        self.assertEqual(self.fl.plugins[2][0]["params"][3][1], 0.0)              # back on

    def test_needs_playback(self):
        self.fl.playing = False
        with self.assertRaises(Err):
            awk_mix.ab_match({"track": 2, "slot": 0})


class GainStageTests(MixBase):
    def test_proposes_balance_neutral_trims(self):
        r = awk_mix.gainstage({"ms": 100})
        rows = {x["index"]: x for x in r["tracks"]}
        self.assertEqual(rows[2]["role"], "bus")
        self.assertAlmostEqual(rows[2]["pre_fader_peak_db"], 1.0)                  # -1 peak, -2 fader
        self.assertAlmostEqual(rows[2]["trim_db"], -7.0)                           # to -6 bus target
        self.assertAlmostEqual(rows[1]["trim_db"], -8.0)                           # Kick (Kontakt): -2 -> -10
        self.assertIn("channel 'Kick'", rows[1]["how"])
        self.assertTrue(r["dry_run"])
        page = open(r["report"], encoding="utf-8").read()
        self.assertIn("Drums", page)
        self.assertIn("too hot", page)
        self.assertTrue(os.path.exists(os.path.join(awk_mix.REPORT_DIR, "gainstage latest.html")))

    def test_apply_moves_channel_and_fader_opposite(self):
        self.fl.plugins[1] = [{"name": "Kiln", "params": [["Drive", 0.5], ["Bypass", 0.0]]}]
        r = awk_mix.gainstage({"ms": 100, "apply": True})
        self.assertEqual(r["applied"], 1)
        self.assertAlmostEqual(self.fl.chans[0]["vol_db"], -8.0)                   # -2 peak -> -10 target
        self.assertAlmostEqual(self.fl.tracks[1]["vol_db"], 8.0)
        self.assertEqual(self.fl.undo_points, 1)


class FlAbToggleTests(Base):
    """The FL-side ab.toggle in the real device script (fake FL modules)."""

    def setUp(self):
        super(FlAbToggleTests, self).setUp()
        self.fl.param_names = {5: "Bypass"}
        self.fl.focused = ("fx", 3, 1)
        self.fl.plugin_name = "Ember"

    def run_cmd(self, cmd, **args):
        args["cmd"] = cmd
        rep = self.dev._build_reply(args)
        self.assertTrue(rep["ok"], rep)
        return rep["result"]

    def test_toggle_focused_plugin_bypass(self):
        self.fl.params[(3, 1, 5)] = 0.0
        r = self.run_cmd("ab.toggle")
        self.assertTrue(r["bypassed"])
        self.assertEqual(self.fl.params[(3, 1, 5)], 1.0)
        self.assertFalse(self.run_cmd("ab.toggle")["bypassed"])

    def test_offset_moves_fader_while_bypassed_and_restores(self):
        self.fl.params[(3, 1, 5)] = 0.0
        self.run_cmd("ab.set_offset", index=3, slot=1, db=2.0)
        before = self.fl.vol[3]
        r = self.run_cmd("ab.toggle", index=3, slot=1)
        self.assertEqual(r["compensated_db"], 2.0)
        self.assertNotEqual(self.fl.vol[3], before)
        self.run_cmd("ab.toggle", index=3, slot=1)
        self.assertEqual(self.fl.vol[3], before)                                    # exact restore
        self.assertEqual(json.load(open(os.path.join(self.io, "ab_offsets.json"))), {"3:1": 2.0})

    def test_no_bypass_param(self):
        self.fl.param_names = {}
        r = self.run_cmd("ab.toggle", index=3, slot=1)
        self.assertIn("no Bypass", r["did"])

    def test_pad_8_is_ab(self):
        self.fl.params[(3, 1, 5)] = 0.0
        from test_console import Ev
        self.dev.OnMidiMsg(Ev(0x90, 43, 100, 9))
        self.assertEqual(self.fl.params[(3, 1, 5)], 1.0)
        self.dev.OnMidiMsg(Ev(0x80, 43, 0, 9))
        self.assertEqual(self.fl.params[(3, 1, 5)], 1.0)                           # release does nothing



class FlMixAbTests(Base):
    """Pad 7: flip between two whole mixes, like the A B buttons in the plugins."""

    def setUp(self):
        super(FlMixAbTests, self).setUp()
        fl, dev = self.fl, self.dev
        fl.muted = {}
        fl.chmuted = {}
        fl.plugin_name = "Ember"
        dev.mixer.isTrackMuted = lambda i: fl.muted.get(i, 0)
        dev.mixer.muteTrack = lambda i, v=-1: fl.muted.__setitem__(i, int(v))
        dev.channels.isChannelMuted = lambda i, g=False: fl.chmuted.get(i, 0)
        dev.channels.muteChannel = lambda i, v=-1, g=False: fl.chmuted.__setitem__(i, int(v))
        dev.plugins.isValid = lambda i, s=-1: (i, s) == (3, 1)
        dev.plugins.getParamCount = lambda i, s=-1: 4240
        dev.plugins.getParamName = lambda p, i, s=-1: "P%d" % p if p < 8 else ""   # FL pads VSTs with blanks
        dev.general.getProjectTitle = lambda: "big song"

    def pad7(self, hold=False):
        from test_console import Ev
        self.dev.OnMidiMsg(Ev(0x90, 42, 100, 9))
        if hold:
            self.dev._pad_down["mix"] -= 2.0
        self.dev.OnMidiMsg(Ev(0x80, 42, 0, 9))

    def test_flip_between_two_mixes(self):
        self.fl.vol[2] = 0.8
        self.fl.params[(3, 1, 2)] = 0.3
        self.pad7()                                   # A saved, now on B (a copy)
        self.assertEqual(self.dev._cmd_mix_ab_state({})["on"], "B")
        self.fl.vol[2] = 0.5                          # change B
        self.fl.params[(3, 1, 2)] = 0.9
        self.fl.muted[4] = 1
        self.pad7()                                   # back to A
        self.assertEqual((self.fl.vol[2], self.fl.params[(3, 1, 2)], self.fl.muted[4]), (0.8, 0.3, 0))
        self.pad7()                                   # B again, as left
        self.assertEqual((self.fl.vol[2], self.fl.params[(3, 1, 2)], self.fl.muted[4]), (0.5, 0.9, 1))
        saved = json.load(open(os.path.join(self.io, "mix_ab", "big song.json")))
        self.assertEqual(saved["on"], 1)
        self.assertEqual(len(saved["slots"][0]["fx"]["3:1"]["v"]), 8)   # FL's padded 4240 -> 8 named

    def test_safety_pad_puts_a_flip_back(self):
        self.pad7()
        self.fl.vol[2] = 0.5
        self.pad7()                                   # A: vol 0.8
        self.assertEqual(self.fl.vol[2], 0.8)
        self.dev.OnMidiMsg(__import__("test_console").Ev(0x90, 41, 100, 9))
        self.dev.OnMidiMsg(__import__("test_console").Ev(0x80, 41, 0, 9))
        self.assertEqual(self.fl.vol[2], 0.5)

    def test_hold_copies_this_mix_to_the_other_side(self):
        self.pad7()                                   # on B
        self.fl.vol[2] = 0.4
        self.pad7(hold=True)                          # copy B -> A, stay on B
        self.assertEqual(self.dev._cmd_mix_ab_state({})["on"], "B")
        self.pad7()                                   # A is now the same mix
        self.assertEqual(self.fl.vol[2], 0.4)

    def test_moved_plugin_is_left_alone(self):
        self.fl.params[(3, 1, 2)] = 0.3
        self.pad7()
        self.fl.params[(3, 1, 2)] = 0.9
        self.fl.plugin_name = "Kiln"                  # a different plugin in that slot now
        self.dev._named_cache.clear()
        self.pad7()
        self.assertEqual(self.fl.params[(3, 1, 2)], 0.9)


if __name__ == "__main__":
    unittest.main()
