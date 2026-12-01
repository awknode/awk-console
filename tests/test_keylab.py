"""Smoke tests for the combined Awknode KeyLab Essential script (stub FL modules)."""
import json
import os
import shutil
import sys
import tempfile
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_console import FL, ROOT  # noqa: E402

KL_DIR = os.path.join(ROOT, "fl", "AwknodeKeyLabEss")
V2_MODULES = ["ArturiaCrossKeyboardEss", "ArturiaVCOL", "KeyLabEssDispatch", "KeyLabEssDisplay",
              "KeyLabEssNavigation", "KeyLabEssPages", "KeyLabEssPlugin", "KeyLabEssProcess",
              "KeyLabEssReturn", "KeyLabEssV2Core", "AwknodeConsoleCore", "device_AwknodeKeyLabEss"]
# Arturia's V2 modules are not shipped in this repo (the installer copies them from the user's
# own FL/Arturia download). Point AWK_ARTURIA_DIR at a folder that has them to run these tests.
ARTURIA_DIR = os.environ.get("AWK_ARTURIA_DIR") or KL_DIR
HAVE_V2 = all(os.path.exists(os.path.join(ARTURIA_DIR, m + ".py")) for m in V2_MODULES[:10])


class Loose(types.ModuleType):
    """Any attribute not defined is a no-op function returning 0 (FL API calls V2 makes
    that these tests don't check, e.g. device.midiOutSysex, patterns.patternNumber)."""

    def __getattr__(self, name):
        if name.startswith("__"):
            raise AttributeError(name)
        return lambda *a, **k: 0


class Ev(object):
    def __init__(self, status, d1, d2):
        self.status = status
        self.midiId = status & 0xF0
        self.midiChan = status & 0x0F
        self.data1 = d1
        self.data2 = d2
        self.controlNum = d1
        self.controlVal = d2
        self.sysex = None
        self.handled = False


@unittest.skipUnless(HAVE_V2, "Arturia KeyLab Essential V2 modules not found; set AWK_ARTURIA_DIR")
class KeyLabTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.io = os.path.join(self.tmp, "io")
        shutil.copytree(os.path.join(ROOT, "fl", "AwknodeConsole", "io"), self.io)
        self.fl = FL()
        mods = {}
        for name, m in self.fl.modules().items():
            loose = Loose(name)
            loose.__dict__.update(m.__dict__)
            mods[name] = loose
        for name in ("device", "patterns", "playlist", "midi"):
            mods[name] = Loose(name)
        mods["midi"].MIDI_CONTROLCHANGE = 0xB0
        mods["midi"].MIDI_NOTEON = 0x90
        mods["midi"].MIDI_NOTEOFF = 0x80
        mods["ui"].getFocusedPluginName = lambda: self.focused_name
        mods["ui"].getProgTitle = lambda: "FL Studio"
        mods["channels"].getChannelName = lambda i: "Kick"
        mods["channels"].channelNumber = lambda: 0
        self.focused_name = "AlleyVerb"
        self._saved = {k: sys.modules.get(k) for k in list(mods) + V2_MODULES}
        for k in V2_MODULES:
            sys.modules.pop(k, None)
        sys.modules.update(mods)
        sys.path.insert(0, KL_DIR)
        sys.path.insert(1, ARTURIA_DIR)
        import AwknodeConsoleCore as AC
        AC.FILE_DIR = self.io
        AC.PROFILES_DIR = os.path.join(self.io, "profiles")
        AC._mode = "file"
        AC._io_mode = "builtin"
        AC._started = True
        import device_AwknodeKeyLabEss as KL
        self.AC, self.KL = AC, KL
        KL.OnInit()
        AC._hw_load_active()
        self.assertIsNone(AC._hw["error"])

    def tearDown(self):
        sys.path.remove(KL_DIR)
        if ARTURIA_DIR in sys.path:
            sys.path.remove(ARTURIA_DIR)
        for k, v in self._saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v
        shutil.rmtree(self.tmp)

    def test_v2_transport_still_works(self):
        e = Ev(0x90, 0x5E, 127)  # DAW-mode Play (Mackie note): V2 acts on release
        self.KL.OnMidiMsg(e)
        self.KL.OnMidiMsg(Ev(0x90, 0x5E, 0))
        self.assertIn(("start",), self.fl.calls)
        self.assertTrue(e.handled)

    def test_mode_detection_switches_profiles(self):
        import KeyLabEssProcess
        self.assertEqual(self.AC._hw["name"], "keylab61")
        self.KL.OnMidiMsg(Ev(0xE0, 0, 64))  # fader pitch bend -> DAW, channel mode
        self.assertEqual(self.AC._hw["name"], "keylab61-daw-channel")
        KeyLabEssProcess.MIXER_MODE = 1
        try:
            self.KL.OnMidiMsg(Ev(0xE0, 0, 64))
            self.assertEqual(self.AC._hw["name"], "keylab61-daw")
        finally:
            KeyLabEssProcess.MIXER_MODE = 0
        self.KL.OnMidiMsg(Ev(0xB0, 74, 60))  # Analog Lab knob 1 -> back
        self.assertEqual(self.AC._hw["name"], "keylab61")

    def test_channel_mode_knobs_and_faders_drive_channel_rack(self):
        self.KL.OnMidiMsg(Ev(0xE0, 0, 64))
        e = Ev(0xB0, 18, 3)  # knob 3, +3
        self.KL.OnMidiMsg(e)
        self.assertTrue(e.handled)
        self.assertEqual([c for c in self.fl.calls if c[0] == "setChannelPan"][-1][1], 2)
        self.KL.OnMidiMsg(Ev(0xE1, 0x7F, 0x7F))  # fader 2 full
        self.assertIn(("setChannelVolume", 1, 1.0, 2), self.fl.calls)

    def test_mixer_mode_faders_drive_mixer_and_v2_keeps_knobs(self):
        import KeyLabEssProcess
        KeyLabEssProcess.MIXER_MODE = 1
        try:
            e = Ev(0xE2, 0x7F, 0x7F)  # fader 3 full
            self.KL.OnMidiMsg(e)
            self.assertTrue(e.handled)
            self.assertIn(("setTrackVolume", 3, 1.0, 2), self.fl.calls)
            self.KL.OnMidiMsg(Ev(0xB0, 16, 3))
            self.assertEqual([c for c in self.fl.calls if c[0] == "setChannelPan"], [])
        finally:
            KeyLabEssProcess.MIXER_MODE = 0

    def test_analog_lab_knob_learned_mapping(self):
        self.fl.focused = ("fx", 2, 0)
        self.KL.OnMidiMsg(Ev(0xB0, 74, 127))  # knob 1 in Analog Lab mode (learned cc 74)
        self.assertIn(("setParamValue", 2, 0, 0, 1.0, 2), self.fl.calls)

    def test_sticky_plugin_with_layout_gaps(self):
        # focused_param still sticks to the last plugin (used by Analog Lab + User 1 plugin mode)
        self.fl.plugin_name = "WaveTag"
        self.fl.param_names = {3: "Rate Hz"}
        self.fl.focused = ("fx", 2, 0)
        self.AC._hw_track_focus()
        self.fl.focused = None
        self.AC._hw["profile"]["controls"].append(
            {"id": "f9", "cc": 90, "channel": 0, "mode": "abs", "target": {"kind": "focused_param", "param": 9}})
        self.AC._hw["by_cc"] = self.AC._hw_index(self.AC._hw["profile"])
        self.KL.OnMidiMsg(Ev(0xB0, 90, 127))  # position 10: past WaveTag's 9-name layout
        self.assertEqual(self.AC._hw["seen"][-1]["did"], "empty in this plugin's layout")
        self.KL.OnMidiMsg(Ev(0xB0, 74, 127))  # knob 1 -> "Rate" not found by fake names -> index 0 fallback
        self.assertEqual([c for c in self.fl.calls if c[0] == "setParamValue"][-1][1:3], (2, 0))

    def test_wheels_pass_through_in_plugin_mode(self):
        self.fl.focused = ("fx", 2, 0)
        for e in (Ev(0xE0, 0, 100), Ev(0xB0, 1, 90)):  # pitch wheel, mod wheel (CC1)
            self.AC.OnMidiMsg(e)
            self.assertFalse(e.handled)
        self.assertEqual([c for c in self.fl.calls if c[0] in ("setParamValue", "setTrackVolume")], [])

    def test_pads_pass_through(self):
        e = Ev(0x99, 36, 100)  # pad on channel 10
        self.KL.OnMidiMsg(e)
        self.assertFalse(e.handled)

    def test_agent_bridge_answers(self):
        rep = self.AC._build_reply({"cmd": "hw.status"})
        self.assertTrue(rep["ok"])
        self.assertIn("keylab61-daw", rep["result"]["profiles"])


if __name__ == "__main__":
    unittest.main()
