import json, os, subprocess, sys, tempfile, unittest
from pathlib import Path
from unittest.mock import patch

from tests.helpers import allow_serving

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = str(ROOT / "server" / "responder.py")


def guard(repo, tool, **ti):
    p = subprocess.run([sys.executable, SCRIPT, "--guard", repo], input=json.dumps(
        {"tool_name": tool, "tool_input": ti}), capture_output=True, text=True, timeout=10)
    return p.returncode


class TestGuard(unittest.TestCase):
    """Repo under $HOME must stay readable; everything outside it must not."""

    def setUp(self):
        allow_serving(self)
        self.tmp = tempfile.TemporaryDirectory(dir=os.path.expanduser("~"))
        self.repo = str(Path(self.tmp.name).resolve() / "repo")
        os.makedirs(self.repo + "/src")
        Path(self.repo, "src/a.py").write_text("x")
        Path(self.repo, ".env").write_text("S=1")
        self.outside = str(Path(self.tmp.name).resolve() / "outside.txt")
        Path(self.outside).write_text("secret")

    def tearDown(self):
        self.tmp.cleanup()

    def test_allows_repo_under_home(self):
        self.assertEqual(guard(self.repo, "Read", file_path=self.repo + "/src/a.py"), 0)
        self.assertEqual(guard(self.repo, "Read", file_path="src/a.py"), 0)
        self.assertEqual(guard(self.repo, "Grep", pattern="x"), 0)
        self.assertEqual(guard(self.repo, "Grep", pattern="x", path="src"), 0)
        self.assertEqual(guard(self.repo, "Glob", pattern="**/*.py"), 0)

    def test_blocks_outside_repo(self):
        self.assertEqual(guard(self.repo, "Read", file_path=self.outside), 2)
        self.assertEqual(guard(self.repo, "Read", file_path="/etc/hosts"), 2)
        self.assertEqual(guard(self.repo, "Read", file_path="../outside.txt"), 2)
        self.assertEqual(guard(self.repo, "Grep", pattern="x", path=os.path.expanduser("~")), 2)
        self.assertEqual(guard(self.repo, "Grep", pattern="x", path="~/.ssh"), 2)
        self.assertEqual(guard(self.repo, "Glob", pattern="../**/*"), 2)
        self.assertEqual(guard(self.repo, "Glob", pattern="/Users/**/*.txt"), 2)

    def test_blocks_hidden_and_secrets_inside_repo(self):
        self.assertEqual(guard(self.repo, "Read", file_path=self.repo + "/.env"), 2)
        self.assertEqual(guard(self.repo, "Grep", pattern="S", path=".git"), 2)

    def test_fails_closed_on_garbage(self):
        p = subprocess.run([sys.executable, SCRIPT, "--guard", self.repo], input="not json",
                           capture_output=True, text=True, timeout=10)
        self.assertEqual(p.returncode, 2)

    def test_symlink_escape_blocked(self):
        try:
            os.symlink(self.outside, self.repo + "/link.txt")
        except OSError as e:
            self.skipTest(f"symlinks not supported: {e}")
        self.assertEqual(guard(self.repo, "Read", file_path="link.txt"), 2)

    def test_build_cmd_installs_guard_hook(self):
        sys.path.insert(0, str(ROOT))
        from server import responder
        cmd = responder.build_cmd("q", self.repo)
        settings = json.loads(cmd[cmd.index("--settings") + 1])
        hook = settings["hooks"]["PreToolUse"][0]
        self.assertEqual(hook["matcher"], "Read|Grep|Glob")
        entry = hook["hooks"][0]
        if responder.WINDOWS:
            self.assertIn("--guard", entry["args"])
        else:
            self.assertIn("--guard", entry["command"])
        self.assertNotIn("~/**", cmd[cmd.index("--disallowedTools") + 1])

    def test_blocks_paths_formerly_filtered_from_questions(self):
        for p in (".env", "~/.ssh/id_rsa", "../x", "/etc/passwd", ".git/config", ".gitconfig", "config.ini"):
            self.assertEqual(guard(self.repo, "Read", file_path=p), 2, p)

    def test_grep_blocks_secret_files_allows_code_and_dirs(self):
        Path(self.repo, "config.ini").write_text("pw=1")
        Path(self.repo, "prod.env").write_text("S=1")
        self.assertEqual(guard(self.repo, "Grep", pattern="pw", path="config.ini"), 2)
        self.assertEqual(guard(self.repo, "Grep", pattern="S", path="prod.env"), 2)
        self.assertEqual(guard(self.repo, "Grep", pattern="x", path="src/a.py"), 0)
        self.assertEqual(guard(self.repo, "Grep", pattern="x", path="src"), 0)

    def test_glob_checks_inside_braces(self):
        for pat in ("{../**,*.py}", "{/etc/*,*.py}", "{*.py,~/x}", "src/{a,..}/x"):
            self.assertEqual(guard(self.repo, "Glob", pattern=pat), 2, pat)
        for pat in ("**/*.{ts,tsx}", "src/**/*.py"):
            self.assertEqual(guard(self.repo, "Glob", pattern=pat), 0, pat)

    def test_glob_blocks_drive_letters(self):
        for pat in ("C:/Users/**", "c:\\Users\\*", "{D:/x,*.py}"):
            self.assertEqual(guard(self.repo, "Glob", pattern=pat), 2, pat)

    def test_windows_colon_rules_when_patched(self):
        sys.path.insert(0, str(ROOT))
        from server import responder

        root = Path(self.repo).resolve()
        with patch.object(responder, "WINDOWS", True):
            for bad in ("src/a.py::$DATA", "src\\a.py:stream", "C:a.py"):
                with self.assertRaises(PermissionError, msg=bad):
                    responder.confine(self.repo, bad)
                with self.assertRaises(PermissionError, msg=bad):
                    responder._check_inside(root, bad)
            self.assertEqual(responder.confine(self.repo, "src/a.py"), str(root / "src" / "a.py"))
            self.assertEqual(responder._check_inside(root, "src/a.py"), root / "src" / "a.py")

    def test_windows_blocks_resolved_credential_and_secret_paths(self):
        sys.path.insert(0, str(ROOT))
        from server import responder

        root = Path(self.repo).resolve()
        (root / "src" / "credentials.json").write_text("{}")
        (root / "src" / "ID_RSA_BACKUP.TXT").write_text("key")
        (root / "src" / "PROD.ENV.JSON").write_text("{}")
        (root / "Secrets").mkdir()
        (root / "Secrets" / "a.py").write_text("x = 1")

        with patch.object(responder, "WINDOWS", True):
            for bad in (
                "src/ID_RSA_BACKUP.TXT",
                "src/PROD.ENV.JSON",
                "src/credentials.json",
                "Secrets/a.py",
            ):
                with self.assertRaises(PermissionError, msg=bad):
                    responder.confine(self.repo, bad)
            for bad in (
                "src/ID_RSA_BACKUP.TXT",
                "src/PROD.ENV.JSON",
                "src/credentials.json",
                "Secrets",
                "Secrets/a.py",
            ):
                with self.assertRaises(PermissionError, msg=bad):
                    responder._check_inside(root, bad)
            self.assertEqual(responder.confine(self.repo, "src/a.py"), str(root / "src" / "a.py"))
            self.assertEqual(responder._check_inside(root, "src/a.py"), root / "src" / "a.py")

        with patch.object(responder, "WINDOWS", False):
            self.assertEqual(responder.confine(self.repo, "src/credentials.json"), str(root / "src" / "credentials.json"))
            self.assertEqual(responder.confine(self.repo, "Secrets/a.py"), str(root / "Secrets" / "a.py"))
            self.assertEqual(responder._check_inside(root, "src/credentials.json"), root / "src" / "credentials.json")
            self.assertEqual(responder._check_inside(root, "Secrets"), root / "Secrets")

    def test_windows_glob_blocks_denied_segments(self):
        import io
        sys.path.insert(0, str(ROOT))
        from server import responder

        with patch.object(responder, "WINDOWS", True), patch("sys.stderr", io.StringIO()):
            for bad in ("*.PEM", "prod.env.", r"**\.git\**", "*Secret*", r"**\.kube\**", "a.txt::$DATA"):
                with self.assertRaises(PermissionError, msg=bad):
                    responder._check_glob(bad)
                payload = json.dumps({"tool_name": "Glob", "tool_input": {"pattern": bad}})
                with patch("sys.stdin", io.StringIO(payload)):
                    self.assertEqual(responder.guard_main(self.repo), 2, bad)
            for ok in ("**/*.{ts,tsx}", "src/**/*.py", "./src/*.py"):
                responder._check_glob(ok)
                payload = json.dumps({"tool_name": "Glob", "tool_input": {"pattern": ok}})
                with patch("sys.stdin", io.StringIO(payload)):
                    self.assertEqual(responder.guard_main(self.repo), 0, ok)

            grep_bad = json.dumps({"tool_name": "Grep", "tool_input": {"pattern": "x", "glob": "*.PEM"}})
            with patch("sys.stdin", io.StringIO(grep_bad)):
                self.assertEqual(responder.guard_main(self.repo), 2)
            grep_ok = json.dumps({"tool_name": "Grep", "tool_input": {"pattern": "*Secret*"}})
            with patch("sys.stdin", io.StringIO(grep_ok)):
                self.assertEqual(responder.guard_main(self.repo), 0)

    def test_windows_blocks_device_names(self):
        sys.path.insert(0, str(ROOT))
        from server import responder

        root = Path(self.repo).resolve()
        with patch.object(responder, "WINDOWS", True):
            for bad in ("src/CON.py", "NUL.txt", "nul"):
                with self.assertRaises(PermissionError, msg=bad):
                    responder.confine(self.repo, bad)
                with self.assertRaises(PermissionError, msg=bad):
                    responder._check_inside(root, bad)
            self.assertEqual(responder.confine(self.repo, "console.py"), str(root / "console.py"))
            self.assertEqual(responder.confine(self.repo, "com10.py"), str(root / "com10.py"))
            self.assertEqual(responder._check_inside(root, "console.py"), root / "console.py")
            self.assertEqual(responder._check_inside(root, "com10.py"), root / "com10.py")

    @unittest.skipUnless(os.name == "nt", "Windows junctions")
    def test_windows_junction_blocked_by_guard(self):
        outside_dir = Path(self.tmp.name).resolve() / "outside_junc"
        outside_dir.mkdir()
        (outside_dir / "secret.txt").write_text("needle")
        link = Path(self.repo) / "junc"
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside_dir)], check=True)
        self.assertEqual(guard(self.repo, "Read", file_path="junc/secret.txt"), 2)
        self.assertEqual(guard(self.repo, "Grep", pattern="needle", path="junc"), 2)

    @unittest.skipUnless(os.name == "nt", "Windows paths")
    def test_windows_paths(self):
        win = self.repo.replace("/", "\\")
        self.assertEqual(guard(self.repo, "Read", file_path=win + "\\src\\a.py"), 0)
        self.assertEqual(guard(self.repo, "Read", file_path=win.upper() + "\\SRC\\A.PY"), 0)
        self.assertEqual(guard(self.repo, "Read", file_path="C:\\Windows\\win.ini"), 2)
        self.assertEqual(guard(self.repo, "Read", file_path=win + "\\src\\a.py::$DATA"), 2)


if __name__ == "__main__":
    unittest.main()
