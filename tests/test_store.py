import json
import os
import stat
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

    def test_deny_and_denied_live_in_store_and_bridge_reexports(self):
        import server.bridge as bridge

        self.assertIs(bridge.DENY, store.DENY)
        self.assertIs(bridge.denied, store.denied)
        self.assertTrue(store.denied("PROD.ENV"))
        self.assertFalse(store.denied("src.py"))

    def test_is_win_device(self):
        for bad in (
            "CON", "con", "CON.py", "NUL.txt", "nul", "PRN", "AUX",
            "CONIN$", "CONOUT$", "CON .txt", "CON:stream",
            "COM1", "COM9", "LPT1", "LPT9", "lpt3.log",
        ):
            self.assertTrue(store.is_win_device(bad), bad)
        for ok in ("console.py", "com10.py", "lpt10.txt", "COM0", "LPT0", "a.py", "null.py"):
            self.assertFalse(store.is_win_device(ok), ok)

    def test_win_system_exe(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("SYSTEMROOT", None)
            ps = store.win_system_exe("WindowsPowerShell", "v1.0", "powershell.exe")
            self.assertIn("System32", ps)
            self.assertTrue(ps.endswith("powershell.exe"))
        with patch.dict(os.environ, {"SYSTEMROOT": r"D:\Win"}):
            tk = store.win_system_exe("taskkill.exe")
            self.assertTrue(tk.startswith(r"D:\Win"))
            self.assertIn("System32", tk)
            self.assertTrue(tk.endswith("taskkill.exe"))

    def test_jwrite_and_secure_jwrite_delete_tmp_on_replace_failure(self):
        for fn in (store.jwrite, store.secure_jwrite):
            with self.subTest(fn=fn.__name__), \
                 patch("os.replace", side_effect=PermissionError("locked")), \
                 patch("time.sleep"):
                with self.assertRaises(PermissionError):
                    fn(self.p, {"ok": True})
                self.assertEqual(list(self.p.parent.glob("*.tmp")), [])

    def test_jwrite_and_secure_jwrite_delete_tmp_on_write_failure(self):
        for fn in (store.jwrite, store.secure_jwrite):
            with self.subTest(fn=fn.__name__):
                with self.assertRaises(TypeError):
                    fn(self.p, {"bad": object()})
                self.assertEqual(list(self.p.parent.glob("*.tmp")), [])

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

    def test_mcp_server_survives_invalid_utf8_byte_on_stdin(self):
        ping = b'{"jsonrpc": "2.0", "id": 7, "method": "ping"}\n'
        p = subprocess.run(
            [sys.executable, str(ROOT / "server/bridge.py")],
            input=b"\xff\n" + ping,
            capture_output=True,
            timeout=10,
            env={**os.environ, "BRIDGE_HOME": self.tmp.name},
        )
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(json.loads(p.stdout), {"jsonrpc": "2.0", "id": 7, "result": {}})

    def test_lock_excludes_another_process(self):
        lock_path = Path(self.tmp.name) / "sub" / "sync.lock"
        child_code = (
            "import sys, time\n"
            f"sys.path.insert(0, {str(ROOT)!r})\n"
            "import server.store as store\n"
            f"with store.lock({str(lock_path)!r}, 5.0):\n"
            "    print('LOCKED', flush=True)\n"
            "    time.sleep(30)\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", child_code],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert proc.stdout is not None and proc.stderr is not None
            line = proc.stdout.readline().strip()
            if line != "LOCKED":
                proc.kill()
                self.fail(f"Child failed to lock ({line!r}): {proc.stderr.read()}")
            with self.assertRaises(store.BridgeError) as ctx:
                with store.lock(lock_path, 0.2):
                    pass
            self.assertIn("syncing", str(ctx.exception).lower())
        finally:
            proc.kill()
            proc.wait(timeout=5)
            if proc.stdout:
                proc.stdout.close()
            if proc.stderr:
                proc.stderr.close()

        with store.lock(lock_path, 1.0):
            self.assertTrue(lock_path.exists())
        self.assertTrue(lock_path.exists())
        if not store.WINDOWS:
            self.assertEqual(stat.S_IMODE(lock_path.stat().st_mode), 0o600)

    def test_lock_creates_parent_and_releases_on_error(self):
        lock_path = Path(self.tmp.name) / "nested" / "dir" / "team.lock"
        with self.assertRaises(RuntimeError):
            with store.lock(lock_path, 1.0):
                raise RuntimeError("boom")
        self.assertTrue(lock_path.exists())
        with store.lock(lock_path, 0.2):
            pass


if __name__ == "__main__":
    unittest.main()
