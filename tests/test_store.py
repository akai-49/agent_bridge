import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import server.store as store

ROOT = Path(__file__).resolve().parent.parent


class TestStore(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.p = Path(self.tmp.name) / "data.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_json_round_trip_keeps_other_scripts(self):
        store.jwrite(self.p, {"name": "आशा"})
        self.assertEqual(store.jread(self.p, {}), {"name": "आशा"})

    def test_jread_reads_utf8(self):  # proves something only on the Windows job
        self.p.write_bytes('{"name": "आशा"}'.encode("utf-8"))
        self.assertEqual(store.jread(self.p, {}), {"name": "आशा"})

    def test_replace_retries_while_another_process_reads(self):
        self.p.write_text("old", encoding="utf-8")
        src = self.p.with_name("new")
        src.write_text("new", encoding="utf-8")
        real, calls = os.replace, []

        def flaky(a, b):
            calls.append(1)
            if len(calls) < 3:
                raise PermissionError("in use")
            real(a, b)

        with patch("os.replace", side_effect=flaky):
            store.replace(src, self.p)
        self.assertEqual(self.p.read_text(encoding="utf-8"), "new")

    def test_replace_gives_up_with_the_real_error(self):
        with patch("os.replace", side_effect=PermissionError("in use")):
            with self.assertRaises(PermissionError):
                store.replace(self.p, self.p)

    def test_win_colon_helper_allows_drive_prefix(self):
        self.assertFalse(store.has_win_colon("C:\\repo\\src\\a.py"))
        self.assertFalse(store.has_win_colon("c:/repo/src/a.py"))
        self.assertTrue(store.has_win_colon("src/a.py::$DATA"))
        self.assertTrue(store.has_win_colon("C:\\repo\\src\\a.py::$DATA"))
        self.assertTrue(store.has_win_colon("C:a.py"))

    def test_mcp_server_reads_utf8_input(self):
        # PYTHONIOENCODING simulates a Windows console code page.
        req = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "tools/call",
            "params": {"name": "bridge_ls", "arguments": {"peer": "आशा"}},
        }
        p = subprocess.run(
            [sys.executable, str(ROOT / "server/bridge.py")],
            input=(json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"),
            capture_output=True,
            timeout=10,
            env={**os.environ, "BRIDGE_HOME": self.tmp.name, "PYTHONIOENCODING": "cp1252"},
        )
        text = json.loads(p.stdout)["result"]["content"][0]["text"]
        self.assertIn("आशा", text)


if __name__ == "__main__":
    unittest.main()
