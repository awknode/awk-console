"""Regression tests for the 2026-11-29 review fixes (B2, B4, B5, B9, B12)."""
import io
import json
import os
import re
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_console import Base, DEVICE, ROOT  # noqa: E402

sys.path.insert(0, os.path.join(ROOT, "connector"))
import awk_console  # noqa: E402

try:
    import numpy as np
except ImportError:
    np = None


class VersionTests(unittest.TestCase):
    def test_fl_build_matches_connector_version(self):
        with open(DEVICE, encoding="utf-8") as f:
            build = re.search(r'^BUILD = "awknode-console-([^"]+)"', f.read(), re.M).group(1)
        self.assertEqual(build, awk_console.VERSION)

    def test_keylab_copy_is_current(self):
        with open(DEVICE, "rb") as f:
            src = f.read().replace(b"\r\n", b"\n").split(b"\n", 1)[1]
        with open(os.path.join(ROOT, "fl", "AwknodeKeyLabEss", "AwknodeConsoleCore.py"), "rb") as f:
            core = f.read().replace(b"\r\n", b"\n").split(b"\n", 1)[1]
        swap = (src.replace(b"\\Hardware\\AwknodeConsole\\io\"", b"\\Hardware\\AwknodeKeyLabEss\\io\"")
                   .replace(b"\\Hardware\\AwknodeConsole\"", b"\\Hardware\\AwknodeKeyLabEss\"")
                   .replace(b"\\device_AwknodeConsole.py\"", b"\\device_AwknodeKeyLabEss.py\""))
        self.assertEqual(core, swap, "run tools/build_keylab.sh")


class HzTests(unittest.TestCase):
    def test_units(self):
        for text, hz in [("250 Hz", 250.0), ("1.5 kHz", 1500.0), ("1k", 1000.0), ("1.5K", 1500.0),
                         ("12kHz", 12000.0), ("80", 80.0)]:
            self.assertAlmostEqual(awk_console._hz(text), hz, msg=text)


class McpRobustnessTests(unittest.TestCase):
    def test_unexpected_tool_error_is_reported_not_raised(self):
        saved = awk_console._tool
        awk_console._tool = lambda name, a: (_ for _ in ()).throw(AttributeError("boom"))
        try:
            res, err = awk_console.handle({"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                           "params": {"name": "fl_status", "arguments": {}}})
        finally:
            awk_console._tool = saved
        self.assertIsNone(err)
        self.assertTrue(res["isError"])
        self.assertIn("AttributeError", res["content"][0]["text"])

    def test_server_survives_bad_messages(self):
        lines = [b"[1, 2]\n", b'"just a string"\n', b"not json\n",
                 b'{"jsonrpc": "2.0", "id": 9, "method": "ping"}\n']
        out = io.BytesIO()
        awk_console.serve(io.BytesIO(b"".join(lines)), out)
        replies = [json.loads(l) for l in out.getvalue().splitlines()]
        self.assertEqual(replies[-1].get("id"), 9)
        self.assertEqual(replies[-1].get("result"), {})
        self.assertEqual(len(replies), 4)

    def test_call_mode_bad_args_is_an_error_not_a_traceback(self):
        err = io.StringIO()
        saved = sys.stderr
        sys.stderr = err
        try:
            rc = awk_console.main(["awk_console.py", "call", "ping", "{not json"])
            rc2 = awk_console.main(["awk_console.py", "call", "ping", "@/no/such/file.json"])
        finally:
            sys.stderr = saved
        self.assertEqual((rc, rc2), (2, 2))
        self.assertIn("bad args", err.getvalue())


@unittest.skipIf(np is None, "numpy missing")
class KeyTests(unittest.TestCase):
    def test_silence_has_no_key(self):
        import awk_audio
        r = awk_audio.key(np, np.zeros(22050 * 2), 22050)
        self.assertIsNone(r["key"])
        self.assertIsNone(r["confidence"])
        json.dumps(r, allow_nan=False)

    def test_tone_still_finds_a_key(self):
        import awk_audio
        sr = 22050
        t = np.arange(sr * 2) / float(sr)
        y = sum(np.sin(2 * np.pi * f * t) for f in (261.63, 329.63, 392.0))  # C major triad
        r = awk_audio.key(np, y, sr)
        self.assertEqual(r["key"], "C major")
        self.assertGreater(r["confidence"], 0.5)


class ChannelNameTests(Base):
    def setUp(self):
        super(ChannelNameTests, self).setUp()
        self.muted, self.solo, self.shown = {}, {}, {}
        dev_ch = self.dev.channels
        dev_ch.isChannelMuted = lambda i, g=False: self.muted.get(i, 0)
        dev_ch.muteChannel = lambda i, v=-1, g=False: self.muted.__setitem__(
            i, (1 - self.muted.get(i, 0)) if v == -1 else v)
        dev_ch.isChannelSolo = lambda i, g=False: self.solo.get(i, 0)
        dev_ch.soloChannel = lambda i, v=-1, g=False: self.solo.__setitem__(
            i, (1 - self.solo.get(i, 0)) if v == -1 else v)
        dev_ch.showEditor = lambda i, v=1, g=False: self.shown.__setitem__(i, v)

    def run_cmd(self, cmd, **args):
        args["cmd"] = cmd
        rep = self.dev._build_reply(args)
        self.assertTrue(rep["ok"], rep)
        return rep["result"]

    def test_mute_solo_editor_by_name(self):
        self.assertEqual(self.run_cmd("channels.mute", name="snare", value=1)["index"], 2)
        self.assertEqual(self.muted, {2: 1})
        self.assertEqual(self.run_cmd("channels.solo", name="808")["index"], 1)
        self.assertEqual(self.run_cmd("channels.open_editor", name="kick")["index"], 0)
        self.assertEqual(self.shown, {0: 1})

    def test_mute_by_index_still_works(self):
        self.assertEqual(self.run_cmd("channels.mute", channel=5, value=1)["index"], 5)


if __name__ == "__main__":
    unittest.main()
