import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import server.bridge as bridge


class TestLocalTools(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name).resolve()
        self.home = base / "home"
        self.me = base / "me"
        self.peer = base / "peer"
        self.home.mkdir()
        self.me.mkdir()
        (self.peer / "src").mkdir(parents=True)

        outside = base / "outside.txt"
        outside.write_text("needle\n")

        (self.peer / "big.txt").write_text(
            "\n".join(f"line {i}" for i in range(1, 1001)) + "\n"
        )
        (self.peer / "min.js").write_text("a" * 100_000)
        (self.peer / ".env").write_text("needle\n")
        (self.peer / "src" / "a.py").write_text("x = 1\nneedle = 2\n")
        os.symlink(outside, self.peer / "link.txt")

        self.env_patch = patch.dict(
            os.environ,
            {"BRIDGE_PATH": str(self.me), "BRIDGE_HOME": str(self.home)},
        )
        self.env_patch.start()
        self.orig_name = os.environ.pop("BRIDGE_NAME", None)

        self.path_patch = patch.multiple(
            bridge,
            PEERS=self.home / "peers.json",
            GRANTS=self.home / "grants.json",
            INBOX=self.home / "inbox",
        )
        self.path_patch.start()

        bridge.jwrite(
            bridge.PEERS,
            {
                "me": {"path": str(self.me), "seen": 0},
                "peer": {"path": str(self.peer), "seen": 0},
            },
        )
        bridge.jwrite(
            bridge.GRANTS,
            [{"owner": "peer", "grantee": "me", "mode": "read", "ts": 0}],
        )

    def tearDown(self):
        self.path_patch.stop()
        self.env_patch.stop()
        if self.orig_name is not None:
            os.environ["BRIDGE_NAME"] = self.orig_name
        self.tmp.cleanup()

    def test_read_pages(self):
        out = bridge.t_read("peer", "big.txt")
        self.assertIn("line 400\n", out)
        self.assertNotIn("line 401\n", out)
        self.assertIn("[lines 1-400 of 1000; pass offset=401 for more]", out)
        self.assertTrue(bridge.t_read("peer", "big.txt", offset=1000).startswith("line 1000"))

    def test_read_small_file_is_unchanged(self):
        self.assertEqual(bridge.t_read("peer", "src/a.py"), "x = 1\nneedle = 2\n")

    def test_read_offset_past_end(self):
        self.assertEqual(bridge.t_read("peer", "big.txt", offset=2000), "[file has 1000 lines]")

    def test_read_caps_long_lines(self):
        out = bridge.t_read("peer", "min.js")
        self.assertLess(len(out), 41_000)
        self.assertTrue(out.startswith("a" * 40_000))
        self.assertIn("capped at 40,000 chars", out)

    def test_grep_skips_denied_and_symlinks(self):
        self.assertEqual(bridge.t_grep("peer", "needle"), "src/a.py:2: needle = 2")

    def test_grep_skips_named_pipe(self):
        os.mkfifo(self.peer / "pipe.txt")
        self.assertEqual(bridge.t_grep("peer", "needle"), "src/a.py:2: needle = 2")

    def test_grep_no_matches(self):
        self.assertEqual(bridge.t_grep("peer", "nonexistent_xyz_pattern"), "no matches")

    def test_grep_bad_regex(self):
        with self.assertRaises(bridge.BridgeError):
            bridge.t_grep("peer", "(")

    def test_grep_needs_grant(self):
        bridge.jwrite(bridge.GRANTS, [])
        with self.assertRaises(bridge.BridgeError):
            bridge.t_grep("peer", "needle")

    def test_ls_reports_truncation(self):
        for i in range(510):
            (self.peer / f"f{i:03}.txt").touch()
        self.assertIn("more entries", bridge.t_ls("peer"))

    def test_denied_secret_files(self):
        for name in (
            ".npmrc",
            ".netrc",
            ".pypirc",
            "prod.env",
            "prod.env.local",
            "prod.tfvars",
            "prod.tfvars.json",
            "terraform.tfstate",
            "terraform.tfstate.backup",
            "cert.p12",
            "cert.pfx",
            "store.jks",
            ".claude-bridge",
        ):
            self.assertTrue(bridge.denied(name), msg=name)
        for name in ("environment.py", "env.py", "setup.cfg", "README.md"):
            self.assertFalse(bridge.denied(name), msg=name)

    def test_write_preserves_utf8_and_lf(self):
        bridge.jwrite(
            bridge.GRANTS,
            [{"owner": "peer", "grantee": "me", "mode": "write", "ts": 0}],
        )
        bridge.t_write("peer", "out.txt", "a\nआ\n")
        self.assertEqual((self.peer / "out.txt").read_bytes(), "a\nआ\n".encode("utf-8"))

    def test_denied_ignores_windows_name_tricks(self):
        for name in ("x.pem.", "x.pem ", "PROD.ENV", "prod.env::$DATA", "id_rsa. ."):
            self.assertTrue(bridge.denied(name), name)
        self.assertFalse(bridge.denied("notes.md"))

    def test_listing_and_search_use_forward_slashes(self):
        self.assertIn("src/a.py", bridge.t_ls("peer", "src"))
        self.assertIn("src/a.py:2:", bridge.t_grep("peer", "needle"))

    def test_resolve_blocks_colon_when_windows(self):
        _, peers = bridge.me()
        with patch.object(bridge, "WINDOWS", True):
            for bad in ("src/a.py::$DATA", "src\\a.py:stream", "C:a.py"):
                with self.assertRaises(bridge.BridgeError, msg=bad):
                    bridge.resolve("peer", peers, bad, "read")
            base, target = bridge.resolve("peer", peers, "src/a.py", "read")
            self.assertEqual(target, base / "src" / "a.py")

    def test_win_colon_helper_allows_drive_prefix(self):
        self.assertFalse(bridge._has_win_colon("C:\\repo\\src\\a.py"))
        self.assertFalse(bridge._has_win_colon("c:/repo/src/a.py"))
        self.assertTrue(bridge._has_win_colon("src/a.py::$DATA"))
        self.assertTrue(bridge._has_win_colon("C:\\repo\\src\\a.py::$DATA"))
        self.assertTrue(bridge._has_win_colon("C:a.py"))


if __name__ == "__main__":
    unittest.main()
