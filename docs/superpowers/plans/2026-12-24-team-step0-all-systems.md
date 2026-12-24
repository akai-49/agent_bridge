# Step 0: Current Plugin on macOS, Linux and Windows Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Make today's two-machine bridge pass its tests on macOS, Linux and Windows, and release it as 0.3.2.

**Architecture:** File helpers move out of `server/bridge.py` into `server/store.py`, so step 1 can reuse them. Windows differences sit behind one constant, `store.WINDOWS`. A GitHub Actions workflow runs the existing tests on all three systems.

**Tech Stack:** Python standard library, `unittest`, GitHub Actions (free for public repos).

**Spec:** `docs/superpowers/specs/2026-12-24-team-mode-design.md`, section "All operating systems".

## Global Constraints

- Python 3.9+ and the standard library only.
- Must work on macOS, Linux and Windows. The docs call Windows experimental until someone has joined from a real Windows laptop.
- If the guard cannot start on Windows, live answers must stay off there.
- 0.3.2 must keep talking to 0.3.1, 0.3.0 and 0.2.0. No change to tokens, sealing, endpoints or status codes.
- macOS and Linux behaviour stays the same, including the responder's guard command.
- No cost. No push, merge or release without the owner's approval.
- Work on local branch `feat/all-systems`.
- Windows branches test `WINDOWS`, never `os.name`, so tests can patch it on a Mac. Patching `os.name` breaks `pathlib`.
- Full test run: start the test modules as separate processes at the same time, at most 4 at once, with `python3 -m unittest tests.<module>`. Every module must report `OK`.

## Review Focus

- A Windows file opened through an alternate name (`prod.env::$DATA`, `x.pem.`) must still be blocked (Task 2).
- A question containing `&` or `"` must never reach a Windows command shell (Task 3).
- Another session reading a state file while it is replaced must not lose the write on Windows (Task 1).
- A path or message in Hindi or another non-Latin script must survive a round trip (Task 1).
- A Windows laptop with an old or npm-installed Claude must get a clear refusal before its one-time invite is used up (Task 3).

---

### Task 1: Shared file helpers, always UTF-8

**Files:**
- Create: `server/store.py`
- Modify: `server/bridge.py` (lines 46-89, 241, 323, 1096-1106), `server/responder.py` (lines 383-390, 536-544)
- Test: `tests/test_store.py`

**Interfaces:**
- Produces, in `server/store.py`:
  - `WINDOWS: bool` = `os.name == "nt"`
  - `class BridgeError(Exception)`
  - `get_home() -> Path`, `jread(p, default)`, `jwrite(p, data) -> None`, `secure_jwrite(p: Path, data: dict) -> None`
  - `replace(src, dst) -> None`
  - `utf8_stdio() -> None`
- `server/bridge.py` imports these names, so `bridge.jread`, `bridge.secure_jwrite`, `bridge.get_home` and `bridge.BridgeError` keep working for the existing tests.

- [ ] **Step 1: Write the failing tests** in `tests/test_store.py`

```python
def test_json_round_trip_keeps_other_scripts(self):
    store.jwrite(self.p, {"name": "आशा"})
    self.assertEqual(store.jread(self.p, {}), {"name": "आशा"})

def test_jread_reads_utf8(self):  # proves something only on the Windows job
    self.p.write_bytes('{"name": "आशा"}'.encode("utf-8"))
    self.assertEqual(store.jread(self.p, {}), {"name": "आशा"})

def test_replace_retries_while_another_process_reads(self):
    self.p.write_text("old", encoding="utf-8")
    src = self.p.with_name("new"); src.write_text("new", encoding="utf-8")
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

def test_mcp_server_reads_utf8_input(self):
    # PYTHONIOENCODING simulates a Windows console code page.
    req = {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
           "params": {"name": "bridge_ls", "arguments": {"peer": "आशा"}}}
    p = subprocess.run([sys.executable, str(ROOT / "server/bridge.py")],
                       input=(json.dumps(req, ensure_ascii=False) + "\n").encode("utf-8"),
                       capture_output=True, timeout=10,
                       env={**os.environ, "BRIDGE_HOME": self.tmp.name, "PYTHONIOENCODING": "cp1252"})
    text = json.loads(p.stdout)["result"]["content"][0]["text"]
    self.assertIn("आशा", text)
```

Add to `tests/test_local.py`: `t_write` of `"a\nआ\n"` stores exactly `"a\nआ\n".encode("utf-8")` (compare `read_bytes()`).

- [ ] **Step 2: Run them.** `python3 -m unittest tests.test_store tests.test_local`. Expected: errors, `server.store` does not exist.
- [ ] **Step 3: Move the helpers to `server/store.py`** and import them in `bridge.py`.
  - `replace`: up to 10 tries, 0.05 s apart, on `PermissionError`; re-raise the last one. Both JSON writers use it.
  - Every `read_text`/`write_text` in `server/` names `encoding="utf-8"`. `t_write` uses `write_bytes`, so Windows does not turn `\n` into `\r\n`.
  - `utf8_stdio` calls `reconfigure(encoding="utf-8")` on stdin, stdout and stderr. Call it first in both `__main__` blocks.
  - The responder's runner arguments gain `"encoding": "utf-8", "errors": "replace"` beside `"text": True`.
- [ ] **Step 4: Run the full test run.** Expected: every module `OK`.
- [ ] **Step 5: Commit** `refactor: shared file helpers, always UTF-8`

---

### Task 2: Path rules for Windows

**Files:**
- Modify: `server/bridge.py` (`denied`, `resolve`, `t_ls`, `t_grep`), `server/responder.py` (`confine`, `_check_inside`, `guard_main`)
- Test: `tests/test_local.py`, `tests/test_guard.py`

**Interfaces:**
- Consumes: `store.WINDOWS`
- Produces: no new names. `denied(name: str) -> bool` keeps its signature.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_local.py
def test_denied_ignores_windows_name_tricks(self):
    for name in ("x.pem.", "x.pem ", "PROD.ENV", "prod.env::$DATA", "id_rsa. ."):
        self.assertTrue(bridge.denied(name), name)
    self.assertFalse(bridge.denied("notes.md"))

def test_listing_and_search_use_forward_slashes(self):
    self.assertIn("src/a.py", bridge.t_ls("peer", "src"))
    self.assertIn("src/a.py:2:", bridge.t_grep("peer", "needle"))

# tests/test_guard.py
def test_glob_blocks_drive_letters(self):
    for pat in ("C:/Users/**", "c:\\Users\\*", "{D:/x,*.py}"):
        self.assertEqual(guard(self.repo, "Glob", pattern=pat), 2, pat)

@unittest.skipUnless(os.name == "nt", "Windows paths")
def test_windows_paths(self):
    win = self.repo.replace("/", "\\")
    self.assertEqual(guard(self.repo, "Read", file_path=win + "\\src\\a.py"), 0)
    self.assertEqual(guard(self.repo, "Read", file_path=win.upper() + "\\SRC\\A.PY"), 0)
    self.assertEqual(guard(self.repo, "Read", file_path="C:\\Windows\\win.ini"), 2)
    self.assertEqual(guard(self.repo, "Read", file_path=win + "\\src\\a.py::$DATA"), 2)
```

Use the peer name that `tests/test_local.py` already sets up.

- [ ] **Step 2: Run them.** `python3 -m unittest tests.test_local tests.test_guard`. Expected: the name-trick and drive-letter tests fail; the Windows test is skipped on a Mac.
- [ ] **Step 3: Implement.**
  - `denied`: compare the part before the first `:` with trailing dots and spaces removed, as well as the full name.
  - `resolve`, `confine` and `_check_inside`: when `WINDOWS`, reject any relative part that contains `:`.
  - The glob check in `guard_main` also refuses a drive letter at the start or after `{` or `,`: `(^|[{,])\s*([/~\\]|[A-Za-z]:)`.
  - `t_ls` and `t_grep` print `relative_to(base).as_posix()`.
- [ ] **Step 4: Run the full test run.** Expected: every module `OK`.
- [ ] **Step 5: Commit** `fix: path rules hold for Windows names`

---

### Task 3: Responder on Windows

**Files:**
- Modify: `server/bridge.py` (`is_responder_alive`, `spawn_responder`, `t_bridge_join`, `t_bridge_serve`, `t_bridge_net_revoke`), `server/responder.py` (`build_cmd`, `handle`)
- Test: `tests/test_bridge_net.py`, `tests/test_responder.py`

**Interfaces:**
- Consumes: `store.WINDOWS`, `store.BridgeError`
- Produces, in `server/responder.py`:
  - `find_claude() -> str`: `"claude"` on macOS and Linux. On Windows, the full path of `claude.exe`.
  - `check_can_serve() -> None`: raises `BridgeError` when live answers are not safe here.

Why these rules: an npm install on Windows provides `claude.cmd`, and starting a `.cmd` passes the peer's question through a command shell. Also, Claude Code allows a tool call when its hook fails to start, unless the hook sets `"onFailure": "block"`, which needs Claude Code 2.1.295.

- [ ] **Step 1: Write the failing tests**

```python
# tests/test_responder.py
def test_windows_needs_claude_exe(self):
    with patch.object(responder, "WINDOWS", True), patch("shutil.which", return_value=None):
        with self.assertRaisesRegex(BridgeError, "claude.exe"):
            responder.check_can_serve()

def test_windows_needs_a_claude_that_blocks_on_hook_failure(self):
    for version, ok in (("2.1.294", False), ("2.1.295", True), ("2.2.0", True), ("garbage", False)):
        done = subprocess.CompletedProcess([], 0, stdout=f"{version} (Claude Code)\n")
        with self.subTest(version), patch.object(responder, "WINDOWS", True), \
             patch("shutil.which", return_value="C:\\c\\claude.exe"), \
             patch("subprocess.run", return_value=done):
            if ok:
                responder.check_can_serve()
            else:
                with self.assertRaisesRegex(BridgeError, "2.1.295"):
                    responder.check_can_serve()

def test_windows_guard_runs_without_a_shell_and_blocks_on_failure(self):
    with patch.object(responder, "WINDOWS", True), patch("shutil.which", return_value="C:\\c\\claude.exe"):
        cmd = responder.build_cmd("q", "C:\\my repo")
    self.assertEqual(cmd[0], "C:\\c\\claude.exe")
    hook = json.loads(cmd[cmd.index("--settings") + 1])["hooks"]["PreToolUse"][0]["hooks"][0]
    self.assertEqual(hook["command"], sys.executable)
    self.assertEqual(hook["args"][1:], ["--guard", "C:\\my repo"])
    self.assertEqual(hook["onFailure"], "block")

def test_other_systems_can_always_serve(self):
    with patch.object(responder, "WINDOWS", False):
        self.assertIsNone(responder.check_can_serve())
        self.assertEqual(responder.find_claude(), "claude")

# tests/test_bridge_net.py
def test_windows_refusal_happens_before_the_invite_is_used(self):
    token = make_token(self.relay_url, "inv1", "jsec1", "key1")  # not an invite made in this folder
    with patch("server.responder.check_can_serve", side_effect=bridge.BridgeError("needs claude.exe")), \
         patch.object(bridge, "relay_urlopen") as net:
        with self.assertRaisesRegex(bridge.BridgeError, "claude.exe"):
            bridge.bridge_join(token, confirm_relay=self.relay_url)
        net.assert_not_called()

def test_windows_finds_the_responder_by_command_line(self):
    cfg = str(bridge.get_net_dir() / "responder_config.json")
    for out, alive in ((f"python.exe responder.py {cfg}", True), ("notepad.exe", False), ("", False)):
        done = subprocess.CompletedProcess([], 0, stdout=out)
        with self.subTest(out), patch.object(bridge, "WINDOWS", True), \
             patch("subprocess.run", return_value=done) as run:
            self.assertEqual(bridge.is_responder_alive(4321), alive)
            self.assertEqual(run.call_args[0][0][0], "powershell")

def test_windows_responder_starts_without_a_window(self):
    with patch.object(bridge, "WINDOWS", True), patch("subprocess.Popen") as popen:
        popen.return_value.pid = 5
        bridge.spawn_responder("cfg.json")
    self.assertEqual(popen.call_args[1]["creationflags"], 0x08000200)
```

Also assert, with `WINDOWS` patched to `True`, that the environment `handle` gives the runner includes `SYSTEMROOT` and `USERPROFILE` when they are set, and does not include `BRIDGE_RELAY_KEY`.

- [ ] **Step 2: Run them.** `python3 -m unittest tests.test_responder tests.test_bridge_net`. Expected: FAIL, the names do not exist.
- [ ] **Step 3: Implement.**
  - `find_claude` on Windows: `shutil.which("claude.exe")`; if missing, raise `BridgeError` saying to install Claude Code with the native Windows installer.
  - `check_can_serve` calls it, then runs `claude.exe --version` with a 15 s timeout and compares the first three numbers with `(2, 1, 295)`. An unreadable version is refused.
  - `t_bridge_join` (before any network call) and `t_bridge_serve` call `responder.check_can_serve()`.
  - `build_cmd` on Windows uses the hook form in the test. The macOS and Linux command string stays as it is.
  - `is_responder_alive` on Windows runs `["powershell", "-NoProfile", "-Command", f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}').CommandLine"]`. `pid` is already checked to be a positive integer. Look for the last two parts of the config path only (`<12-character folder key>\responder_config.json`), because PowerShell can garble a user name that is not in Latin letters.
  - `spawn_responder` adds `creationflags=0x08000200` (no window, new process group) only on Windows. The names do not exist in `subprocess` on a Mac, so use the number with a comment.
  - The runner's environment on Windows also passes `SYSTEMROOT, USERPROFILE, HOMEDRIVE, HOMEPATH, APPDATA, LOCALAPPDATA, PATHEXT, TEMP, TMP, COMSPEC`.
  - `t_bridge_net_revoke` catches `OSError` around `os.kill`.
- [ ] **Step 4: Run the full test run.** Expected: every module `OK`.
- [ ] **Step 5: Commit** `feat: responder can run on Windows, refuses when the guard is not safe`

---

### Task 4: Tests on three systems, docs, version 0.3.2

**Files:**
- Create: `.github/workflows/tests.yml`
- Modify: tests that assume Unix, `README.md`, `docs/TWO-MACHINE-TEST.md`, `.claude-plugin/plugin.json`, `server/bridge.py` (`serverInfo` version)

- [ ] **Step 1: Write the workflow.** Triggers: `push` and `pull_request`. `permissions: contents: read`. `fail-fast: false`. `timeout-minutes: 10`. Steps: `actions/checkout`, `actions/setup-python`, `python -m unittest -v`. Matrix:

| System | Python |
|---|---|
| `ubuntu-latest` | 3.9, 3.14 |
| `windows-latest` | 3.9, 3.14 |
| `macos-latest` | 3.14 (3.9 is run on the owner's Mac) |

- [ ] **Step 2: Mark the tests that are about Unix only.** Checks for mode `0o600` or `0o644` run only when `os.name != "nt"`. Tests that create symlinks skip when `os.symlink` raises `OSError`. Skip nothing else without a comment giving the reason.
- [ ] **Step 3: Update the docs.**
  - Compatibility lines say `0.3.2`, `0.3.1`, `0.3.0` and `0.2.0` can talk to each other.
  - New "Windows (experimental)" section: `python3 --version` must work in a new terminal before installing the plugin; if it does not, install Python from python.org and accept the offer to add its folder (`%LocalAppData%\Python\bin`) to `PATH`; answering questions needs the native Claude Code installer and version 2.1.295 or later; files in `%USERPROFILE%\.claude-bridge` are protected by the user's Windows account, not by file mode.
  - Version `0.3.2` in both places.
- [ ] **Step 4: Run the full test run on Python 3.14 and 3.9**, then `claude plugin validate .`. Expected: `OK` twice, validation passes.
- [ ] **Step 5: Commit** `ci: test on macOS, Linux and Windows; 0.3.2 docs`
- [ ] **Step 6: Ask the owner before pushing `feat/all-systems`.** GitHub can only run the tests on a pushed branch.
- [ ] **Step 7: Read the results** with `gh run watch` and `gh run view --log-failed`. Fix real failures in the code, not by skipping tests, and push again until all five jobs pass. If the PowerShell process check or a real spawned responder fails on Windows, treat that as a product bug.
- [ ] **Step 8: Run the real two-folder check on the Mac** with live Claude answers, to show that nothing changed there.
- [ ] **Step 9: Independent review** of the whole branch, then ask the owner before merging to `main`.
