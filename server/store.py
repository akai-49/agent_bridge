"""Shared UTF-8 file, JSON, and stdio helpers for agent-bridge."""
from __future__ import annotations

from contextlib import contextmanager
import errno
import fnmatch
import json
import os
import sys
import time
from pathlib import Path, PureWindowsPath
from typing import Any, Iterator

WINDOWS: bool = os.name == "nt"

DENY = [".env*", "*.pem", "*.key", "id_rsa*", "id_ed25519*", ".git", ".ssh", ".aws",
        "*credential*", "*secret*", "node_modules", "__pycache__", ".venv",
        ".npmrc", ".netrc", ".pypirc", "*.env", "*.env.*", "*.tfvars*", "*.tfstate*",
        "*.p12", "*.pfx", "*.jks", ".claude-bridge"]

_WIN_DEVICES = frozenset(
    {"CON", "PRN", "AUX", "NUL", "CONIN$", "CONOUT$"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)


def denied(name: str) -> bool:
    low = name.lower()
    base = low.split(":", 1)[0].rstrip(". ")
    return any(fnmatch.fnmatch(low, pat) or fnmatch.fnmatch(base, pat) for pat in DENY)


def is_win_device(part: str) -> bool:
    """Return True if part names a reserved Windows DOS device."""
    head = part.split(":", 1)[0].split(".", 1)[0].rstrip(" ").upper()
    return head in _WIN_DEVICES


def win_system_exe(*parts: str) -> str:
    """Return the path to an executable in the Windows System32 directory."""
    return str(Path(os.environ.get("SYSTEMROOT") or r"C:\Windows", "System32", *parts))


class BridgeError(Exception):
    pass


def get_home() -> Path:
    return Path(os.environ.get("BRIDGE_HOME") or Path.home() / ".claude-bridge")


def replace(src: Path | str, dst: Path | str) -> None:
    """Replace dst with src, retrying briefly on PermissionError."""
    for attempt in range(10):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(0.05)


def jread(p: Path | str, default: Any) -> Any:
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except Exception:
        return default


def jwrite(p: Path | str, data: Any) -> None:
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
    try:
        tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
        replace(tmp, p)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


def secure_jwrite(p: Path, data: dict) -> None:
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
    try:
        flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
        fd = os.open(tmp, flags, 0o600)
        with open(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1)
            f.flush()
            os.fsync(f.fileno())  # a power cut must not lose a team's only keys
        os.chmod(tmp, 0o600)
        replace(tmp, p)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass


def has_win_colon(raw: str) -> bool:
    """Return True if raw contains ':' in any part outside a drive-letter root."""
    p = PureWindowsPath(raw)
    parts = p.parts
    if p.is_absolute() and len(p.drive) == 2 and p.drive[0].isalpha() and p.drive[1] == ":":
        parts = parts[1:]
    return any(":" in part for part in parts)


def utf8_stdio() -> None:
    """Reconfigure standard streams to UTF-8 when supported."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")


@contextmanager
def lock(path: Path | str, timeout: float = 10.0) -> Iterator[None]:
    """Acquire an exclusive cross-process advisory file lock, or raise BridgeError."""
    if WINDOWS:
        import msvcrt
    else:
        import fcntl

    lock_path = Path(path)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
    deadline = time.monotonic() + timeout
    locked = False
    try:
        while True:
            try:
                if WINDOWS:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                locked = True
                break
            except OSError as e:
                if not (
                    isinstance(e, (BlockingIOError, PermissionError))
                    or e.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK, errno.EDEADLK)
                ):
                    raise
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise BridgeError(
                        "Another Claude session is syncing. Try again in a few seconds."
                    ) from None
                time.sleep(min(0.05, remaining))
        yield
    finally:
        if locked:
            try:
                if WINDOWS:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
                else:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            except OSError:
                pass
        os.close(fd)
