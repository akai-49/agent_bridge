"""Shared UTF-8 file, JSON, and stdio helpers for agent-bridge."""
from __future__ import annotations

import json
import os
import sys
import time
from pathlib import Path, PureWindowsPath
from typing import Any

WINDOWS: bool = os.name == "nt"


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
    tmp.write_text(json.dumps(data, indent=1), encoding="utf-8")
    replace(tmp, p)


def secure_jwrite(p: Path, data: dict) -> None:
    p = Path(p)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(tmp, flags, 0o600)
    with open(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1)
    os.chmod(tmp, 0o600)
    replace(tmp, p)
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
            stream.reconfigure(encoding="utf-8")
