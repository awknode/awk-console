"""Hardware-free repository checks for Awk Console.

These checks validate source syntax, controller profile wiring, the connector's
MCP stdio protocol, MIDI serialization, and the studio dry-run boundary. They do
not load FL Studio modules or contact a MIDI device.
"""

import ast
import json
import struct
import sys
import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from connector import awk_console  # noqa: E402


class RepositorySourceTests(unittest.TestCase):
    def test_python_sources_parse(self):
        sources = sorted(path for path in ROOT.rglob("*.py") if ".git" not in path.parts)
        self.assertTrue(sources, "expected Python sources in the repository")
        for path in sources:
            with self.subTest(path=path.relative_to(ROOT)):
                ast.parse(path.read_text(encoding="utf-8"), filename=str(path))

    def test_controller_profiles_are_valid_and_selected_profiles_exist(self):
        profiles = sorted((ROOT / "fl").glob("*/io/profiles/*.json"))
        self.assertTrue(profiles, "expected controller profile JSON files")
        for path in profiles:
            with self.subTest(profile=path.relative_to(ROOT)):
                data = json.loads(path.read_text(encoding="utf-8"))
                self.assertIsInstance(data, dict)
                self.assertEqual(data.get("name"), path.stem)
                self.assertIsInstance(data.get("controls"), list)
                self.assertIsInstance(data.get("plugin_maps"), dict)

        selectors = sorted((ROOT / "fl").glob("*/io/active_profile.txt"))
        self.assertTrue(selectors, "expected active profile selectors")
        for selector in selectors:
            selected = selector.read_text(encoding="utf-8").strip()
            with self.subTest(selector=selector.relative_to(ROOT)):
                self.assertTrue(selected, "active profile selector must not be empty")
                self.assertTrue(
                    (selector.parent / "profiles" / (selected + ".json")).is_file(),
                    f"active profile {selected!r} does not exist",
                )


class ConnectorProtocolTests(unittest.TestCase):
    def test_mcp_stdio_handshake_and_tool_listing_need_no_fl_instance(self):
        messages = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 4, "method": "method/does-not-exist"},
        ]
        stdin = BytesIO("\n".join(json.dumps(item) for item in messages).encode("utf-8"))
        stdout = BytesIO()

        awk_console.serve(stdin, stdout)

        replies = [json.loads(line) for line in stdout.getvalue().splitlines()]
        self.assertEqual([reply["id"] for reply in replies], [1, 2, 3, 4])
        self.assertEqual(replies[0]["result"]["serverInfo"]["name"], "awknode-console")
        self.assertEqual(replies[1]["result"], {})
        tools = replies[2]["result"]["tools"]
        self.assertTrue(tools)
        self.assertEqual(len({tool["name"] for tool in tools}), len(tools))
        self.assertIn("error", replies[3])

    def test_midi_writer_creates_a_well_formed_type_zero_file(self):
        with TemporaryDirectory() as temp_dir:
            midi_path = Path(temp_dir) / "test.mid"
            result = awk_console.awk_audio.write_midi(
                [{"pitch": 60, "start": 0, "length": 1, "velocity": 1}],
                str(midi_path),
                bpm=120,
            )

            self.assertEqual(Path(result), midi_path)
            data = midi_path.read_bytes()
            self.assertEqual(data[:4], b"MThd")
            header_length, file_type, track_count, division = struct.unpack(">IHHH", data[4:14])
            self.assertEqual((header_length, file_type, track_count, division), (6, 0, 1, 960))
            self.assertEqual(data[14:18], b"MTrk")
            track_length = int.from_bytes(data[18:22], "big")
            track = data[22:]
            self.assertEqual(len(track), track_length)
            self.assertIn(b"\x00\xff\x51\x03\x07\xa1\x20", track)  # 120 BPM
            self.assertIn(b"\x00\x90\x3c\x7f", track)  # note-on, C4, velocity 127
            self.assertIn(b"\x87\x40\x80\x3c\x00", track)  # note-off after 960 ticks
            self.assertTrue(track.endswith(b"\x00\xff\x2f\x00"))

    def test_studio_tidy_defaults_to_read_only_dry_run(self):
        studio = awk_console.awk_studio
        self.assertIsNotNone(studio)
        calls = []

        def fake_call(command, args=None, timeout=None):
            calls.append(command)
            if command == "mixer.list":
                return [
                    {"index": 0, "name": "Master", "color": None, "pan": 0.0},
                    {"index": 1, "name": "Insert 1", "color": None, "pan": 0.0},
                ]
            if command == "channels.list":
                return [{"index": 0, "name": "Kick", "target": 1, "color": None}]
            if command == "batch":
                self.assertIsNotNone(args)
                results = []
                for item in args["cmds"]:
                    calls.append(item["cmd"])
                    if item["cmd"] == "mixer.routes":
                        results.append({"ok": True, "result": {"sends_to": [{"index": 0}]}})
                    else:
                        results.append({"ok": True, "result": []})
                return results
            self.fail(f"unexpected command in dry run: {command}")

        previous_call, previous_error = studio.call, studio.StudioError
        try:
            studio.bind(fake_call, awk_console.ConsoleError)
            result = studio.tidy({"do": ["names"]})
        finally:
            studio.bind(previous_call, previous_error)

        self.assertTrue(result["dry_run"])
        self.assertEqual(len(result["plan"]), 1)
        self.assertEqual(result["plan"][0]["op"], "rename")
        self.assertEqual(result["plan"][0]["from"], "Insert 1")
        self.assertEqual(result["plan"][0]["to"], "Kick")
        self.assertNotIn("undo.point", calls)
        self.assertFalse(
            {"mixer.set_name", "channels.set_name", "mixer.set_color", "channels.set_color"}
            & set(calls)
        )


if __name__ == "__main__":
    unittest.main()
