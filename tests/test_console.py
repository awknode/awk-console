"""Tests for Awknode Console with stub FL modules (no FL needed).

Run:  python3 -m unittest discover -s tests -v
"""
import json
import math
import os
import shutil
import sys
import tempfile
import threading
import time
import types
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEVICE = os.path.join(ROOT, "fl", "AwknodeConsole", "device_AwknodeConsole.py")
PROFILES = os.path.join(ROOT, "fl", "AwknodeConsole", "io", "profiles")


class FL(object):
    """Minimal fake of the FL API surface the hardware layer touches."""

    def __init__(self):
        self.vol = {i: 0.8 for i in range(20)}
        self.pan = {i: 0.0 for i in range(20)}
        self.params = {}
        self.calls = []
        self.focused = None  # None | ("fx", track, slot) | ("gen", channel)
        self.selected_channel = 0
        self.selected_track = 3
        self.param_names = {}
        self.chvol = {}
        self.chpan = {}
        self.plugin_name = "Some Synth"

    def modules(self):
        fl = self
        m = {}
        g = types.ModuleType("general")
        g.getVersion = lambda: 40
        g.safeToEdit = lambda: 1
        g.saveUndo = lambda *a: fl.calls.append(("saveUndo",) + a)
        g.undoUp = lambda *a: fl.calls.append(("undoUp",) + a)
        m["general"] = g
        mx = types.ModuleType("mixer")
        mx.trackCount = lambda: 20
        mx.getTrackVolume = lambda i, mode=0: fl.vol[i]
        mx.getTrackPan = lambda i: fl.pan[i]
        mx.getTrackName = lambda i: "Insert %d" % i
        mx.isTrackMuted = lambda i: 0
        mx.isTrackSolo = lambda i: 0
        mx.trackNumber = lambda: fl.selected_track

        def set_vol(i, v, pickup=0):
            fl.vol[i] = v
            fl.calls.append(("setTrackVolume", i, round(v, 4), pickup))
        mx.setTrackVolume = set_vol

        def set_pan(i, v, pickup=0):
            fl.pan[i] = v
            fl.calls.append(("setTrackPan", i, round(v, 4), pickup))
        mx.setTrackPan = set_pan
        m["mixer"] = mx
        pl = types.ModuleType("plugins")
        pl.isValid = lambda i, s=-1: True
        pl.getParamCount = lambda i, s=-1: 16
        pl.getParamName = lambda p, i, s=-1: fl.param_names.get(p, "Param %d" % p)
        pl.getPluginName = lambda i, s=-1: fl.plugin_name
        pl.getParamValue = lambda p, i, s=-1: fl.params.get((i, s, p), 0.5)

        def set_param(v, p, i, s=-1, pickup=0):
            fl.params[(i, s, p)] = v
            fl.calls.append(("setParamValue", i, s, p, round(v, 4), pickup))
        pl.setParamValue = set_param
        m["plugins"] = pl
        tr = types.ModuleType("transport")
        for name in ("start", "stop", "record", "setLoopMode"):
            setattr(tr, name, (lambda n: lambda *a: fl.calls.append((n,)))(name))
        tr.isPlaying = lambda: 0
        m["transport"] = tr
        ui = types.ModuleType("ui")

        def get_focused(wid):
            f = fl.focused
            if f is None:
                return 0
            return int(wid == 5 or (wid == 6 and f[0] == "fx") or (wid == 7 and f[0] == "gen"))
        ui.getFocused = get_focused
        ui.getFocusedFormID = lambda: (fl.focused[1] << 22) + (fl.focused[2] << 16)
        m["ui"] = ui
        ch = types.ModuleType("channels")
        ch.selectedChannel = lambda: fl.selected_channel
        ch.channelCount = lambda *a: 12

        def get_chvol(i, mode=0, g=False):
            v = fl.chvol.get(i, 0.78)
            if mode == 0:
                return v
            return 20 * math.log10(v) if v > 0 else float("-inf")
        ch.getChannelVolume = get_chvol
        ch.getChannelName = lambda i, g=False: ["Kick", "808 Astronomic", "Snare"][i] if i < 3 else "Ch %d" % i

        def set_pitch(i, v, mode=0):
            fl.calls.append(("setChannelPitch", i, round(v, 3), mode))
        ch.setChannelPitch = set_pitch
        ch.getChannelPan = lambda i: fl.chpan.get(i, 0.0)

        def set_chvol(i, v, pickup=0, g=False):
            fl.chvol[i] = v
            fl.calls.append(("setChannelVolume", i, round(v, 4), pickup))
        ch.setChannelVolume = set_chvol

        def set_chpan(i, v, pickup=0):
            fl.chpan[i] = v
            fl.calls.append(("setChannelPan", i, round(v, 4), pickup))
        ch.setChannelPan = set_chpan
        m["channels"] = ch
        return m


def load_device(io_dir, fl):
    with open(DEVICE, encoding="utf-8") as f:
        src = f.read()
    src = src.replace(
        'FILE_DIR = r"C:\\Users\\quick\\Documents\\Image-Line\\FL Studio\\Settings\\Hardware\\AwknodeConsole\\io"',
        "FILE_DIR = %r" % io_dir)
    assert "FILE_DIR = %r" % io_dir in src
    saved = {k: sys.modules.get(k) for k in fl.modules()}
    sys.modules.update(fl.modules())
    try:
        mod = types.ModuleType("device_AwknodeConsole")
        exec(compile(src, DEVICE, "exec"), mod.__dict__)
    finally:
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
    mod._mode = "file"
    mod._io_mode = "builtin"
    mod._started = True
    return mod


class Ev(object):
    def __init__(self, status, d1, d2, chan=0):
        self.status = status | chan
        self.midiChan = chan
        self.data1 = d1
        self.data2 = d2
        self.handled = False


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.io = os.path.join(self.tmp, "io")
        shutil.copytree(os.path.join(ROOT, "fl", "AwknodeConsole", "io"), self.io)
        kp = os.path.join(self.io, "profiles", "keylab61.json")
        with open(kp) as f:
            prof = json.load(f)
        for c in prof["controls"]:
            c["cc"] = None  # tests start unlearned, whatever the real profile holds
            if c["id"].startswith("fader") and c["id"] != "fader9":
                c["target"] = {"kind": "mixer_volume", "offset": int(c["id"][5:]) - 1}  # engine tests
        with open(kp, "w") as f:
            json.dump(prof, f)
        self.fl = FL()
        self.dev = load_device(self.io, self.fl)
        self.dev._hw_load_active()
        self.assertIsNone(self.dev._hw["error"])

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def cmd(self, name, **args):
        args["cmd"] = name
        rep = self.dev._build_reply(args)
        self.assertTrue(rep["ok"], rep)
        return rep["result"]

    def bind(self, cid, cc, chan=0):
        self.cmd("hw.map", control=cid, cc=cc, channel=chan)

    def cc(self, cc, val, chan=0):
        e = Ev(0xB0, cc, val, chan)
        self.dev.OnMidiMsg(e)
        return e


class ProfileTests(Base):
    def test_shipped_profiles_load(self):
        st = self.cmd("hw.status")
        self.assertEqual(st["profile"], "keylab61")
        self.assertEqual(st["mapped"], 0)
        self.assertIn("knob1", st["unmapped"])
        self.assertEqual(sorted(st["profiles"]), ["generic", "keylab61", "keylab61-daw", "keylab61-daw-channel"])
        self.assertEqual(self.cmd("ping")["build"], self.dev.BUILD)

    def test_bad_profiles_are_refused(self):
        good = self.cmd("hw.profile.get")["profile"]
        for breaker in (
            lambda p: p["controls"][0].update(cc=200),
            lambda p: p["controls"][0].update(target={"kind": "explode"}),
            lambda p: p["controls"][1].update(id="knob1"),
            lambda p: [p["controls"][0].update(cc=5), p["controls"][1].update(cc=5)],
            lambda p: p["controls"][0].update(mode="weird"),
        ):
            p = json.loads(json.dumps(good))
            breaker(p)
            rep = self.dev._build_reply({"cmd": "hw.profile.set", "name": "x", "profile": p})
            self.assertFalse(rep["ok"], p)
        self.assertEqual(self.cmd("hw.status")["profile"], "keylab61")  # untouched

    def test_profile_name_cannot_escape_folder(self):
        for bad in ("../evil", "a/b", "C:x", ""):
            rep = self.dev._build_reply({"cmd": "hw.profile.activate", "name": bad})
            self.assertFalse(rep["ok"])


class MappingTests(Base):
    def test_fader_sets_bank_track_volume_with_pickup(self):
        self.bind("fader1", 20)
        e = self.cc(20, 127)
        self.assertTrue(e.handled)
        self.assertIn(("setTrackVolume", 1, 1.0, 2), self.fl.calls)
        self.cmd("hw.bank", bank=1)
        self.cc(20, 0)
        self.assertIn(("setTrackVolume", 9, 0.0, 2), self.fl.calls)

    def test_knob_follows_focused_effect_then_generator(self):
        self.bind("knob3", 30)
        self.fl.focused = ("fx", 5, 2)
        self.cc(30, 127)
        self.assertIn(("setParamValue", 5, 2, 2, 1.0, 2), self.fl.calls)
        self.fl.focused = ("gen",)
        self.fl.selected_channel = 4
        self.cc(30, 0)
        self.assertIn(("setParamValue", 4, -1, 2, 0.0, 2), self.fl.calls)

    def test_plugin_layout_by_name(self):
        self.bind("knob1", 30)
        self.fl.focused = ("fx", 0, 3)
        self.fl.plugin_name = "AlleyVerb"
        self.fl.param_names = {9: "Decay", 8: "Size"}
        self.cc(30, 127)  # knob 1 -> "Size" (param 8), not param 0
        self.assertIn(("setParamValue", 0, 3, 8, 1.0, 2), self.fl.calls)
        self.fl.plugin_name = "Unknown FX"
        self.cc(30, 0)  # no layout -> param 0
        self.assertIn(("setParamValue", 0, 3, 0, 0.0, 2), self.fl.calls)

    def test_eq_layout_case_insensitive_and_gap(self):
        self.bind("knob8", 31)
        self.fl.focused = ("fx", 2, 0)
        self.fl.plugin_name = "fruity parametric eq 2"
        self.fl.param_names = {6: "Band 7 level"}
        self.cmd("hw.map", control="knob7", cc=32)
        self.cc(32, 127)  # knob 7 -> Band 7 level
        self.assertIn(("setParamValue", 2, 0, 6, 1.0, 2), self.fl.calls)
        self.cmd("hw.map", control="fader8", cc=33, target={"kind": "focused_param", "param": 15})
        self.cc(33, 127)  # fader 8 is empty for Parametric EQ 2
        self.assertEqual(self.cmd("hw.seen")["seen"][-1]["did"], "empty in this plugin's layout")

    def test_midi_layout_passes_cc_through(self):
        self.bind("knob8", 31)
        self.fl.focused = ("fx", 2, 0)
        self.fl.plugin_name = "omnisphere"
        self.assertFalse(self.cc(31, 100).handled)  # not handled: FL forwards it to the plugin
        self.assertEqual(self.cmd("hw.seen")["seen"][-1]["did"], "pass")
        self.assertEqual([c for c in self.fl.calls if c[0] == "setParamValue"], [])

    def test_midi_out_drives_awk_labelled_knobs_only(self):
        self.bind("knob8", 31)
        self.fl.focused = ("fx", 2, 0)
        self.fl.plugin_name = "MIDI Out"
        self.fl.param_names = {8: "K8"}
        self.cc(31, 127)
        self.assertIn(("setParamValue", 2, 0, 8, 1.0, 2), self.fl.calls)
        self.fl.param_names = {}  # plain MIDI Out (no Awknode preset): touch nothing, esp. the patch selector
        self.dev._param_cache.clear()
        self.fl.calls.clear()
        self.cc(31, 0)
        self.assertEqual([c for c in self.fl.calls if c[0] == "setParamValue"], [])

    def test_wheels_relay_through_selected_midi_out(self):
        self.fl.plugin_name = "MIDI Out"
        self.fl.selected_channel = 2
        self.fl.param_names = {9: "MOD"}
        e = self.cc(1, 127)
        self.assertTrue(e.handled)
        self.assertIn(("setParamValue", 2, -1, 9, 1.0, 2), self.fl.calls)
        pb = Ev(0xE0, 0x7F, 0x7F, 0)
        self.dev.OnMidiMsg(pb)
        self.assertTrue(pb.handled)
        self.assertIn(("setChannelPitch", 2, 1.0, 0), self.fl.calls)

    def test_wheels_pass_for_other_instruments(self):
        self.fl.plugin_name = "Serum 2"
        self.fl.selected_channel = 7
        self.assertFalse(self.cc(1, 64).handled)
        pb = Ev(0xE0, 0, 64, 0)
        self.dev.OnMidiMsg(pb)
        self.assertFalse(pb.handled)

    def pad(self, note, on, vel=100):
        e = Ev(0x99 if on else 0x89, note, vel if on else 64)
        self.dev.OnMidiMsg(e)
        return e

    def test_pad_talk_press_and_release_events(self):
        self.cmd("hw.events")
        self.assertTrue(self.pad(40, True).handled)
        self.assertTrue(self.pad(40, False).handled)
        ev = self.cmd("hw.events")["events"]
        self.assertEqual([(e["name"], e["action"]) for e in ev], [("talk", "press"), ("talk", "release")])
        self.assertEqual(ev[1]["gesture"], "tap")
        self.assertNotIn(("undoUp",), self.fl.calls)

    def test_safety_pad_tap_falls_back_to_fl_undo(self):
        for _ in range(2):
            self.pad(41, True)
            self.pad(41, False)
        self.assertEqual(self.fl.calls.count(("undoUp",)), 2)

    def test_safety_pad_puts_back_agent_changes(self):
        self.fl.params[(2, 0, 5)] = 0.25
        self.dev._execute({"cmd": "undo.point", "name": "audio: brighten"})
        self.cmd("plugins.set_param", index=2, slot=0, param=5, value=0.9)
        self.cmd("plugins.set_param", index=2, slot=0, param=5, value=0.7)
        self.assertEqual(self.cmd("undo.log")["groups"][-1]["changes"], 1)
        self.pad(41, True)
        self.pad(41, False)
        self.assertAlmostEqual(self.fl.params[(2, 0, 5)], 0.25)
        self.assertNotIn(("undoUp",), self.fl.calls)

    def test_safety_pad_hold_is_stop_not_undo(self):
        self.cmd("hw.events")
        self.pad(41, True)
        self.dev._pad_down["agentB"] -= 2.0  # held 2 s
        self.pad(41, False)
        ev = self.cmd("hw.events")["events"][-1]
        self.assertEqual((ev["gesture"], ev.get("did")), ("hold", None))
        self.assertNotIn(("undoUp",), self.fl.calls)

    def test_other_pads_still_play(self):
        self.assertFalse(self.pad(36, True).handled)

    def test_channel_volume_relative_db_by_name_and_safety_undo(self):
        self.fl.chvol[1] = 0.5  # about -6.02 dB in the fake taper
        r = self.dev._execute({"cmd": "channels.set_volume", "name": "808", "delta_db": -2})
        self.assertAlmostEqual(r["vol_db"], -8.02, delta=0.06)
        self.pad(41, True)
        self.pad(41, False)  # safety pad puts it back
        self.assertAlmostEqual(self.fl.chvol[1], 0.5)

    def test_relative_encoder(self):
        self.cmd("hw.map", control="knob1", cc=40, mode="rel64")
        self.fl.focused = ("gen",)
        self.cc(40, 64 + 13)  # +13 steps
        v = [c for c in self.fl.calls if c[0] == "setParamValue"][-1]
        self.assertAlmostEqual(v[4], 0.5 + 13 / 127.0, places=3)
        self.assertEqual(v[5], 0)  # relative moves don't use pickup

    def test_buttons_fire_on_press_only(self):
        self.bind("play", 50)
        self.bind("bank_up", 51)
        self.cc(50, 127)
        self.cc(50, 0)
        self.assertEqual([c for c in self.fl.calls if c[0] == "start"], [("start",)])
        self.cc(51, 127)
        self.assertEqual(self.cmd("hw.bank")["bank"], 1)

    def test_agent_button_queues_event(self):
        self.bind("agent_a", 60)
        self.cc(60, 127)
        self.cc(60, 0)
        ev = self.cmd("hw.events")["events"]
        self.assertEqual([e["name"] for e in ev], ["agent_a"])
        self.assertEqual(self.cmd("hw.events")["events"], [])

    def test_notes_and_unmapped_ccs_pass_through(self):
        self.bind("fader1", 20)
        note = Ev(0x90, 60, 100)
        self.dev.OnMidiMsg(note)
        self.assertFalse(note.handled)
        self.assertFalse(self.cc(99, 64).handled)
        self.assertEqual(self.cmd("hw.seen")["seen"][-1]["cc"], 99)

    def test_learn_binds_in_order_and_saves(self):
        self.cmd("hw.learn", ids=["fader1", "fader2", "play"])
        self.cc(70, 10)
        self.cc(70, 12)   # same fader moving: swallowed, not re-bound
        self.cc(71, 5)
        self.cc(72, 127)
        st = self.cmd("hw.status")
        self.assertIsNone(st["learning"])
        self.assertEqual([b["cc"] for b in st["last_learn"]], [70, 71, 72])
        with open(os.path.join(self.io, "profiles", "keylab61.json")) as f:
            saved = json.load(f)
        ccs = {c["id"]: c["cc"] for c in saved["controls"]}
        self.assertEqual((ccs["fader1"], ccs["fader2"], ccs["play"]), (70, 71, 72))
        self.assertEqual([c for c in self.fl.calls if c[0] == "setTrackVolume"], [])  # learning moved nothing
        self.cc(70, 127)
        self.assertIn(("setTrackVolume", 1, 1.0, 2), self.fl.calls)

    def test_simulate(self):
        self.bind("fader2", 21)
        r = self.cmd("hw.simulate", cc=21, value=64)
        self.assertTrue(r["handled"])
        self.assertIn("track 2", r["record"]["did"])


class MmcTests(Base):
    def test_mmc_play_stop_record(self):
        class S(object):
            handled = False
        for cmd, want in ((2, "start"), (1, "stop"), (6, "record")):
            e = S()
            e.sysex = bytes([0xF0, 0x7F, 0x7F, 0x06, cmd, 0xF7])
            self.dev.OnSysEx(e)
            self.assertTrue(e.handled)
            self.assertEqual(self.fl.calls[-1], (want,))
        self.assertEqual(self.cmd("hw.seen")["seen"][-1]["status"], "SYSEX")


class ConnectorTests(Base):
    def test_round_trip_and_mcp(self):
        os.environ["AWK_CONSOLE_IO"] = self.io
        sys.path.insert(0, os.path.join(ROOT, "connector"))
        import importlib
        import awk_console
        importlib.reload(awk_console)
        stop = threading.Event()

        def fl_idle():
            while not stop.is_set():
                self.dev._file_poll()
                time.sleep(0.01)
        t = threading.Thread(target=fl_idle)
        t.start()
        try:
            self.assertTrue(awk_console.call("ping")["pong"])
            self.assertEqual(awk_console.call("hw.status")["profile"], "keylab61")
            with self.assertRaises(awk_console.ConsoleError):
                awk_console.call("no.such.cmd")
            init, _ = awk_console.handle({"jsonrpc": "2.0", "id": 1, "method": "initialize",
                                          "params": {"protocolVersion": "2025-06-18"}})
            self.assertEqual(init["serverInfo"]["name"], "awknode-console")
            tools, _ = awk_console.handle({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
            self.assertIn("fl_call", [x["name"] for x in tools["tools"]])
            res, _ = awk_console.handle({"jsonrpc": "2.0", "id": 3, "method": "tools/call",
                                         "params": {"name": "fl_call",
                                                    "arguments": {"cmd": "hw.map",
                                                                  "args": {"control": "fader1", "cc": 20}}}})
            self.assertFalse(res["isError"], res)
            res, _ = awk_console.handle({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                                         "params": {"name": "fl_status", "arguments": {}}})
            self.assertEqual(json.loads(res["content"][0]["text"])["hardware"]["mapped"], 1)
            self.assertIsNone(awk_console.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}))
        finally:
            stop.set()
            t.join()


if __name__ == "__main__":
    unittest.main()
