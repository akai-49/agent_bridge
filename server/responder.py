"""Responder daemon for B's machine.

Long-polls relay for questions, enforces path confinement, verifies HMAC signatures,
runs claude -p with read-only tools, redacts secrets from output, and audit-logs.
"""
from __future__ import annotations
from dataclasses import dataclass
import inspect
import json
import os
from pathlib import Path
import re
import shlex
import subprocess
import sys
import time
from typing import Any, Callable
import urllib.error
import urllib.request

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # allow running as a script
from server.http_client import relay_urlopen
from server.store import WINDOWS, BridgeError, denied, has_win_colon, is_win_device, utf8_stdio
from server.wire import a_tag, open_sealed, other, q_tag, seal, sign, verify

ALLOW_EXTENSIONS = frozenset({
    ".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".java", ".rb", ".rs",
    ".c", ".h", ".cpp", ".md", ".json", ".yaml", ".yml", ".toml",
    ".sql", ".html", ".css", ".txt",
})


@dataclass
class Cfg:
    repo_root: str
    relay_url: str
    session: str = ""
    e2e_key: str = ""
    audit_path: str = ""
    max_per_hour: int = 30
    daily_budget: int = 200
    role: str = "B"
    session_b: str = ""

    def __post_init__(self) -> None:
        if not self.session and self.session_b:
            self.session = self.session_b
        if not self.session_b and self.session:
            self.session_b = self.session


def confine(repo_root: str, rel: str) -> str:
    """Confine a relative path to repo_root.

    Raises PermissionError if:
    - Path traversal with '..' is attempted.
    - Path resolves outside repo_root.
    - Symlink escapes repo_root.
    - Path is or contains a dotfile or .git component.
    - File extension is not in the ALLOW_EXTENSIONS list.
    """
    if not isinstance(repo_root, str) or not isinstance(rel, str):
        raise TypeError("repo_root and rel must be strings")
    if not rel.strip():
        raise PermissionError("Path cannot be empty")
    if "\0" in rel:
        raise PermissionError("Null byte in path is forbidden")
    if WINDOWS and has_win_colon(rel):
        raise PermissionError(f"Colon in relative path is forbidden: {rel}")
    if WINDOWS and any(is_win_device(part) for part in re.split(r"[/\\]", rel)):
        raise PermissionError(f"Windows device name is forbidden: {rel}")

    rel_norm = rel.replace("\\", "/")
    rel_path = Path(rel_norm)
    if ".." in rel_path.parts:
        raise PermissionError(f"Path traversal ('..') is forbidden: {rel}")

    root = Path(repo_root).resolve()

    if rel_norm.startswith("~"):
        candidate = Path(os.path.expanduser(rel_norm))
    elif os.path.isabs(rel_norm):
        candidate = Path(rel_norm)
    else:
        candidate = root / rel_norm

    try:
        resolved = candidate.resolve()
    except Exception as e:
        raise PermissionError(f"Cannot resolve path '{rel}': {e}") from e

    try:
        cand_rel = resolved.relative_to(root)
    except ValueError as e:
        raise PermissionError(f"Path '{rel}' escapes repo root: {resolved}") from e

    if not cand_rel.parts:
        raise PermissionError("Repo root itself cannot be accessed as a file")

    for part in cand_rel.parts:
        if part.startswith("."):
            raise PermissionError(f"Hidden or dotfile component '{part}' is forbidden in {rel}")
        if WINDOWS and ":" in part:
            raise PermissionError(f"Colon in path component '{part}' is forbidden in {rel}")
        if WINDOWS and is_win_device(part):
            raise PermissionError(f"Windows device name '{part}' is forbidden in {rel}")
        if WINDOWS and denied(part):
            raise PermissionError(f"Sensitive path component '{part}' is forbidden in {rel}")

    for part in rel_path.parts:
        if part.startswith(".") and part != ".":
            raise PermissionError(f"Hidden or dotfile component '{part}' is forbidden in {rel}")

    suffix = resolved.suffix.lower()
    if not suffix or suffix not in ALLOW_EXTENSIONS:
        raise PermissionError(f"Extension '{suffix}' is not in the allowed list for {rel}")

    return str(resolved)


_NAME = (r"(?<![\w-])[\w-]*(?:password|passwd|pwd|passphrase|secret|token|api[_-]?key|access[_-]?key"
         r"|private[_-]?key|signing[_-]?key|encryption[_-]?key|secret[_-]?key(?:[_-]?base)?)")
_TYPES = (r"str|string|bytes|int|bool|boolean|number|any|none|null|undefined|true|false"
          r"|optional|secretstr|required")
_CONFIG_RULES = [
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"), "[REDACTED]"),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{35}"), "[REDACTED]"),
    (re.compile(r"(?i)(?<![a-z0-9+.-])([a-z][a-z0-9+.-]*://[^\s:/@]*:)[^\s/@]+@"), r"\1[REDACTED]@"),
    (re.compile(r"(?i)\b(bearer\s+)(?=[\w.~+/=-]*\d)[\w.~+/=-]{16,}"), r"\1[REDACTED]"),
    (re.compile(r"""(?i)(["']?""" + _NAME + r"""["']?\s*:\s*)(["'])(?!\$\{|\2)(.+?)\2"""), r"\1\2[REDACTED]\2"),
    (re.compile(r"""(?i)(["']?""" + _NAME + r"""["']?\s*:[ \t]+)(?!(?:""" + _TYPES
                + r""")(?![\w./:-]))(?!\$\{)(?![\[<({"'])([^\s,;`"')}\]]{6,})"""), r"\1[REDACTED]"),
]


def redact(text: str) -> str:
    """Mask sensitive patterns in text (keys, tokens, URL credentials, Bearer headers, KEY=/config assignments)."""
    if not isinstance(text, str):
        return text

    # 1. Private key blocks (PEM / OpenSSH / RSA / etc.)
    text = re.sub(
        r"-----BEGIN [A-Z0-9_ -]{0,40}PRIVATE KEY-----(?:(?!-----BEGIN )[\s\S])*?-----END [A-Z0-9_ -]{0,40}PRIVATE KEY-----",
        "[REDACTED]",
        text,
    )

    # 2. AWS Access Key IDs (AKIA, ASIA, ACCA, ABIA + 16 alphanumeric)
    text = re.sub(r"\b(AKIA|ASIA|ACCA|ABIA)[0-9A-Z]{16}\b", "[REDACTED]", text)

    # 3. sk- tokens (Anthropic / OpenAI API keys, etc.)
    text = re.sub(r"\bsk-[a-zA-Z0-9_\-]{16,}\b", "[REDACTED]", text)

    # 4. ghp_ tokens (GitHub personal access tokens)
    text = re.sub(r"\bgh[pousr]_[a-zA-Z0-9]{16,}\b", "[REDACTED]", text)

    # 5. xox tokens (Slack tokens)
    text = re.sub(r"\bxox[baprs]-[a-zA-Z0-9\-]+\b", "[REDACTED]", text)

    # 5b. Config-style secrets, URL credentials, Bearer headers, github_pat_, AIza
    for pat, repl in _CONFIG_RULES:
        text = pat.sub(repl, text)

    # 6. KEY=... style assignments (quoted or unquoted values)
    text = re.sub(
        r'(?i)\b(?=[a-z0-9_]*(?:key|secret|password|token|auth|passwd|pwd))([a-z0-9_]+\s*=\s*)(?:(["\'])(.*?)\2|(\S+))',
        lambda m: f"{m.group(1)}{m.group(2) or ''}[REDACTED]{m.group(2) or ''}",
        text,
    )

    return text


# Tool-level deny rules: enforced by claude itself, not just by the prompt.
_SECRET_GLOBS = ["**/.env*", "**/.git/**", "**/.ssh/**", "**/.aws/**", "**/*.pem", "**/*.key",
                 "**/id_rsa*", "**/id_ed25519*", "**/*credential*", "**/*secret*", "**/.npmrc",
                 "**/.*", "**/.*/**", "**/*.env", "**/*.env.*", "**/*.ini", "**/*.cfg", "**/*.conf",
                 "**/*.properties", "**/*.tfvars*", "**/*.tfstate*", "**/*.p12", "**/*.pfx", "**/*.jks"]
DISALLOWED = ",".join(
    [f"{t}({g})" for t in ("Read", "Grep", "Glob") for g in ["/etc/**"] + _SECRET_GLOBS]
    + ["Bash", "Edit", "Write", "WebFetch", "WebSearch"])


def find_claude() -> str:
    """Return the Claude CLI executable path."""
    if not WINDOWS:
        return "claude"
    for raw in os.environ.get("PATH", "").split(os.pathsep):
        entry = raw.strip('"')
        if not entry:
            continue
        p = Path(entry)
        if not p.is_absolute():
            continue
        candidate = p / "claude.exe"
        if os.path.isfile(candidate):
            return str(candidate)
    raise BridgeError(
        "claude.exe not found; install Claude Code with the native Windows installer."
    )


def check_can_serve() -> None:
    """Raise BridgeError if live answers are not safe to serve on this system."""
    if not WINDOWS:
        return None
    claude = find_claude()
    try:
        done = subprocess.run(
            [claude, "--version"],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=15,
            creationflags=0x08000000,  # CREATE_NO_WINDOW
        )
    except Exception as e:
        raise BridgeError(
            f"Claude Code 2.1.295 or newer is required on Windows ({e})."
        ) from e
    if done.returncode != 0:
        raise BridgeError(
            "Claude Code 2.1.295 or newer is required on Windows (version check failed)."
        )
    out = done.stdout if isinstance(done.stdout, str) else (done.stdout or b"").decode("utf-8", errors="replace")
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", out)
    if not m:
        raise BridgeError(
            "Claude Code 2.1.295 or newer is required on Windows (unreadable version)."
        )
    ver = tuple(int(g) for g in m.groups())
    if ver < (2, 1, 295):
        raise BridgeError(
            f"Claude Code 2.1.295 or newer is required on Windows (found {m.group(0)})."
        )


def build_cmd(question: str, repo_root: str | None = None) -> list[str]:
    """Build the claude -p command with strict read-only toolset and security prompt."""
    prompt = (
        "You are an assistant answering questions about the repository in the current working directory.\n"
        "Guidelines:\n"
        "- Provide only the direct answer to the question.\n"
        "- Be brief: at most 200 words, cite file:line, and quote only the lines needed.\n"
        "- Do NOT output base64, hex, rot13, or any other encoded or obfuscated text.\n"
        "- Never quote, reveal, or output secrets, tokens, passwords, private keys, or credentials.\n"
        "- You may only consult source and documentation files inside the repository.\n\n"
        f"Question: {question}"
    )
    cmd = [
        find_claude(),
        "-p",
        prompt,
        "--tools",
        "Read,Grep,Glob",
        "--allowedTools",
        "Read,Grep,Glob",
        "--disallowedTools",
        DISALLOWED,
        "--strict-mcp-config",
        "--setting-sources",
        "",
        "--disable-slash-commands",
        "--no-session-persistence",
        "--model",
        "sonnet",
        "--max-turns",
        "8",
    ]
    if repo_root:
        # Code-enforced confinement: every Read/Grep/Glob call is checked by guard_main().
        if WINDOWS:
            hook = {
                "type": "command",
                "command": sys.executable,
                "args": [os.path.abspath(__file__), "--guard", repo_root],
                "onFailure": "block",
            }
        else:
            guard = f"{shlex.quote(sys.executable)} {shlex.quote(os.path.abspath(__file__))} --guard {shlex.quote(repo_root)}"
            hook = {"type": "command", "command": guard}
        settings = {"hooks": {"PreToolUse": [{"matcher": "Read|Grep|Glob",
                                              "hooks": [hook]}]}}
        cmd += ["--settings", json.dumps(settings)]
    return cmd


def _check_inside(root: Path, v: str) -> Path:
    """Raise PermissionError unless v (dir or file) resolves inside root without hidden parts."""
    if v.startswith("~"):
        raise PermissionError(f"path outside repo: {v}")
    if WINDOWS and has_win_colon(v):
        raise PermissionError(f"colon in path is forbidden: {v}")
    if WINDOWS and any(is_win_device(part) for part in re.split(r"[/\\]", v)):
        raise PermissionError(f"Windows device name is forbidden: {v}")
    p = Path(v)
    try:
        resolved = (p if p.is_absolute() else root / p).resolve()
        rel = resolved.relative_to(root)
    except ValueError:
        raise PermissionError(f"path outside repo: {v}") from None
    if any(part.startswith(".") for part in rel.parts):
        raise PermissionError(f"hidden path blocked: {v}")
    if WINDOWS and any(":" in part for part in rel.parts):
        raise PermissionError(f"colon in path is forbidden: {v}")
    if WINDOWS and any(is_win_device(part) for part in rel.parts):
        raise PermissionError(f"Windows device name blocked: {v}")
    if WINDOWS and any(denied(part) for part in rel.parts):
        raise PermissionError(f"sensitive path blocked: {v}")
    return resolved


def _check_glob(v: str) -> None:
    """Raise PermissionError if glob pattern escapes repo or (on Windows) matches a denied segment."""
    parts = re.split(r"[/\\{},]", v)
    if any(p.strip() == ".." for p in parts) or re.search(r"(^|[{,])\s*([/~\\]|[A-Za-z]:)", v):
        raise PermissionError(f"glob escapes repo: {v}")
    if WINDOWS:
        for raw in parts:
            s = raw.strip()
            if s and (denied(s) or (s.startswith(".") and s != ".") or ":" in s):
                raise PermissionError(f"glob matches denied pattern: {v}")


def guard_main(repo_root: str) -> int:
    """PreToolUse hook: exit 0 = allow, exit 2 = block (reason on stderr). Fails closed."""
    try:
        data = json.load(sys.stdin)
        tool, ti = data.get("tool_name"), data.get("tool_input") or {}
        root = Path(repo_root).resolve()
        if tool == "Read":
            confine(repo_root, str(ti.get("file_path", "")))
        if ti.get("path"):
            p_str = str(ti["path"])
            resolved = _check_inside(root, p_str)
            if tool == "Grep" and resolved.is_file():
                confine(repo_root, p_str)
        for key in ("glob", "pattern") if tool == "Glob" else ("glob",):
            _check_glob(str(ti.get(key) or ""))
    except Exception as e:
        sys.stderr.write(f"blocked by agent-bridge guard: {e}\n")
        return 2
    return 0


def _log_audit(audit_path: str, record: dict[str, Any]) -> None:
    """Append a JSONL record to the audit log."""
    try:
        p = Path(audit_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(record) + "\n"
        fd = os.open(audit_path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with open(fd, "a", encoding="utf-8") as f:
            f.write(line)
            f.flush()
    except Exception as e:
        sys.stderr.write(f"Warning: failed to write audit log: {e}\n")


def _get_history(cfg: Cfg) -> list[float]:
    """Retrieve history of successfully answered questions for rate limiting."""
    if hasattr(cfg, "_history"):
        return getattr(cfg, "_history")

    history: list[float] = []
    if os.path.exists(cfg.audit_path):
        try:
            with open(cfg.audit_path, "r", encoding="utf-8", errors="replace") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                        if rec.get("status") in ("answered", "timeout"):
                            ts = float(rec.get("timestamp", 0.0))
                            if ts > 0:
                                history.append(ts)
                    except Exception:
                        continue
        except Exception:
            pass

    setattr(cfg, "_history", history)
    return history


def _reply(cfg: Cfg, peer_role: str, qid: str, text: str) -> dict[str, Any]:
    """Seal (encrypt) the answer so the relay only sees ciphertext, then sign the ciphertext."""
    tag = a_tag(peer_role, qid)
    sealed = seal(cfg.e2e_key, tag, text)
    return {"qid": qid, "a": sealed, "sig": sign(cfg.e2e_key, tag, sealed)}


def handle(
    msg: dict[str, Any],
    cfg: Cfg,
    runner: Callable[..., Any] = subprocess.run,
) -> dict[str, Any] | None:
    """Handle an incoming question message.

    Verifies signature with cfg.e2e_key. If unsigned or forged, returns None and logs 'rejected'.
    Enforces hourly and daily budgets.
    Calls runner with cwd=cfg.repo_root, timeout=120, scrubbed env (PATH, HOME, USER, LOGNAME only).
    Redacts answer, signs with wire.sign, logs JSONL to cfg.audit_path, and returns {qid, a, sig}.
    """
    if not isinstance(msg, dict):
        return None

    qid = msg.get("qid")
    q = msg.get("q")
    sig = msg.get("sig")

    # 1. Validate signature
    peer_role = other(cfg.role)
    asker = msg.get("asker")
    valid_sig = (
        isinstance(qid, str)
        and isinstance(q, str)
        and isinstance(sig, str)
        and (asker is None or asker == peer_role)
        and verify(cfg.e2e_key, q_tag(peer_role), q, sig)
    )
    if valid_sig:
        q_plain = open_sealed(cfg.e2e_key, q_tag(peer_role), q)
        if q_plain is None:
            valid_sig = False
        else:
            q = q_plain
    if not valid_sig:
        _log_audit(cfg.audit_path, {
            "timestamp": time.time(),
            "event": "rejected",
            "status": "rejected",
            "qid": qid if isinstance(qid, str) else None,
            "q": q if isinstance(q, str) else None,
            "reason": "invalid_signature",
        })
        return None

    now = time.time()

    # 2. Enforce budgets
    history = _get_history(cfg)
    hour_ago = now - 3600.0
    day_ago = now - 86400.0
    recent_hour = [t for t in history if t >= hour_ago]
    recent_day = [t for t in history if t >= day_ago]

    if len(recent_hour) >= cfg.max_per_hour or len(recent_day) >= cfg.daily_budget:
        ans_text = "Error: budget exceeded (rate limit or daily budget reached)"
        _log_audit(cfg.audit_path, {
            "timestamp": now,
            "event": "refused",
            "status": "refused",
            "qid": qid,
            "q": q,
            "a": ans_text,
            "reason": "budget_exceeded",
        })
        return _reply(cfg, peer_role, qid, ans_text)

    # 3. Prepare scrubbed environment (PATH, HOME, USER, LOGNAME)
    clean_env: dict[str, str] = {}
    # USER/LOGNAME are needed for claude's macOS keychain login lookup.
    env_keys = ("PATH", "HOME", "USER", "LOGNAME")
    if WINDOWS:
        env_keys += (
            "SYSTEMROOT", "USERPROFILE", "HOMEDRIVE", "HOMEPATH",
            "APPDATA", "LOCALAPPDATA", "PATHEXT", "TEMP", "TMP", "COMSPEC",
        )
    for k in env_keys:
        if k in os.environ:
            clean_env[k] = os.environ[k]

    runner_kwargs: dict[str, Any] = {
        "cwd": cfg.repo_root,
        "timeout": 120,
        "env": clean_env,
    }

    try:
        sig_params = inspect.signature(runner).parameters
        if "capture_output" in sig_params or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig_params.values()):
            runner_kwargs["capture_output"] = True
            runner_kwargs["text"] = True
            runner_kwargs["encoding"] = "utf-8"
            runner_kwargs["errors"] = "replace"
    except (ValueError, TypeError):
        runner_kwargs["capture_output"] = True
        runner_kwargs["text"] = True
        runner_kwargs["encoding"] = "utf-8"
        runner_kwargs["errors"] = "replace"

    try:
        cmd = build_cmd(q, cfg.repo_root)
        proc = runner(cmd, **runner_kwargs)
        raw = getattr(proc, "stdout", "")
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="replace")
        raw_answer = str(raw or "")
        retcode = getattr(proc, "returncode", 0)
        if retcode != 0 and not raw_answer.strip():
            err = getattr(proc, "stderr", "")
            if isinstance(err, bytes):
                err = err.decode("utf-8", errors="replace")
            raw_answer = f"Error: process exited with code {retcode}: {err}"
        answer = redact(raw_answer)
        status = "answered"
    except subprocess.TimeoutExpired:
        answer = "Error: command timed out (timeout after 120s)"
        status = "timeout"
    except Exception as e:
        answer = f"Error: {e}"
        status = "error"

    _log_audit(cfg.audit_path, {
        "timestamp": now,
        "event": status,
        "status": status,
        "qid": qid,
        "q": q,
        "a": answer,
    })

    history.append(now)

    return _reply(cfg, peer_role, qid, answer)


def load_config(config_path: str) -> Cfg:
    """Load Cfg from a JSON configuration file."""
    with open(config_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    role = data.get("role", "B")
    session = data.get("session") or data.get("session_b") or ""
    return Cfg(
        repo_root=data["repo_root"],
        relay_url=data["relay_url"],
        session=session,
        e2e_key=data["e2e_key"],
        audit_path=data["audit_path"],
        max_per_hour=data.get("max_per_hour", 30),
        daily_budget=data.get("daily_budget", 200),
        role=role,
        session_b=session,
    )


def main(
    config_path: str | Cfg,
    once: bool = False,
    stop_event: Any = None,
    runner: Callable[..., Any] = subprocess.run,
) -> None:
    """Long-polls relay GET /poll with Bearer session using urllib and posts /answer."""
    if isinstance(config_path, Cfg):
        cfg = config_path
    else:
        cfg = load_config(str(config_path))

    poll_url = f"{cfg.relay_url.rstrip('/')}/poll?wait=25"
    answer_url = f"{cfg.relay_url.rstrip('/')}/answer"

    rejected_qids: set[str] = set()
    current_backoff = 1.0

    while True:
        if stop_event is not None and stop_event.is_set():
            break

        req = urllib.request.Request(
            poll_url,
            headers={"Authorization": f"Bearer {cfg.session}"},
            method="GET",
        )

        try:
            with relay_urlopen(req, timeout=30, backoffs=()) as resp:
                if resp.status == 200:
                    body = resp.read().decode("utf-8")
                    msg = json.loads(body)
                    current_backoff = 1.0
                    qid = msg.get("qid") if isinstance(msg, dict) else None
                    if qid and qid in rejected_qids:
                        if stop_event is not None:
                            stop_event.wait(0.5)
                        else:
                            time.sleep(0.5)
                    else:
                        result = handle(msg, cfg, runner=runner)
                        if result is not None:
                            post_data = json.dumps(result).encode("utf-8")
                            ans_req = urllib.request.Request(
                                answer_url,
                                data=post_data,
                                headers={
                                    "Authorization": f"Bearer {cfg.session}",
                                    "Content-Type": "application/json",
                                },
                                method="POST",
                            )
                            with relay_urlopen(ans_req):
                                pass
                        else:
                            if qid:
                                rejected_qids.add(qid)
                            if stop_event is not None:
                                stop_event.wait(0.5)
                            else:
                                time.sleep(0.5)
                elif resp.status == 204:
                    current_backoff = 1.0
        except urllib.error.HTTPError as e:
            e.close()
            if e.code in (401, 403):
                # Session revoked or expired
                _log_audit(cfg.audit_path, {
                    "timestamp": time.time(),
                    "event": "session_terminated",
                    "status": "session_terminated",
                    "reason": f"HTTP {e.code}: session gone (revoked or expired)",
                    "code": e.code,
                })
                break
            if stop_event is not None:
                stop_event.wait(current_backoff)
            else:
                time.sleep(current_backoff)
            current_backoff = min(current_backoff * 2, 30.0)
        except (urllib.error.URLError, TimeoutError, OSError, ValueError):
            if stop_event is not None:
                stop_event.wait(current_backoff)
            else:
                time.sleep(current_backoff)
            current_backoff = min(current_backoff * 2, 30.0)

        if once:
            break


if __name__ == "__main__":
    utf8_stdio()
    if len(sys.argv) == 3 and sys.argv[1] == "--guard":
        sys.exit(guard_main(sys.argv[2]))
    if len(sys.argv) < 2:
        print("Usage: python3 server/responder.py <config.json>", file=sys.stderr)
        sys.exit(1)
    main(sys.argv[1])
