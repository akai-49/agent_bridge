"""Team mode invite codes, encryption, state management, and Discord sync.

Python 3.9+ compatible, standard library only.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import json
from pathlib import Path
import secrets
import time
from typing import Any
import unicodedata

import server.discord_api as discord_api
import server.store as store
import server.wire as wire

_CODE_ERROR = "The invite code is incomplete or not a team invite code."
_MAX_MSG_CHARS = 20000
_MAX_SEEN = 200


class AccessLost(store.BridgeError):
    """Raised when the bot no longer has access to the team channel."""


def team_path() -> Path:
    """Return the path to team.json under the current BRIDGE_HOME."""
    return store.get_home() / "team" / "team.json"


def load() -> dict | None:
    """Load team state, returning None if absent or raising BridgeError if damaged."""
    p = team_path()
    if not p.exists():
        return None
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise store.BridgeError(
            f"The team file on this laptop is damaged: {p}. Ask your manager for a new invite code, or restore a backup."
        ) from None
    v = data.get("v") if isinstance(data, dict) else None
    if not isinstance(data, dict) or isinstance(v, bool) or v != 1:
        raise store.BridgeError(
            f"The team file on this laptop is damaged: {p}. Ask your manager for a new invite code, or restore a backup."
        )
    return data


def save(state: dict) -> None:
    """Atomically write team state with private permissions."""
    store.secure_jwrite(team_path(), state)


def team_lock(timeout: float = 10.0):
    """Acquire the cross-process lock outside the team directory."""
    return store.lock(store.get_home() / "team.lock", timeout=timeout)


def slug(role: str) -> str:
    """Convert a role name to its channel/key slug."""
    s = unicodedata.normalize("NFC", role).casefold()
    out: list[str] = []
    in_sep = False
    for ch in s:
        if unicodedata.category(ch)[0] in ("L", "M", "N"):
            out.append(ch)
            in_sep = False
        elif out and not in_sep:
            out.append("-")
            in_sep = True
    return "".join(out).strip("-")


def check_name(value: str, what: str) -> str:
    """Validate and normalize a team, member, or role name."""
    if not isinstance(value, str):
        raise store.BridgeError(f"{what} must be a string.")
    norm = unicodedata.normalize("NFC", value)
    for ch in norm:
        if ch not in ("\u200c", "\u200d") and not ch.isprintable():
            raise store.BridgeError(f"{what} contains invalid characters.")
    cleaned = " ".join(norm.split())
    if not (1 <= len(cleaned) <= 40):
        raise store.BridgeError(f"{what} must be 1 to 40 characters.")
    if not any(unicodedata.category(ch).startswith("L") for ch in cleaned):
        raise store.BridgeError(f"{what} must contain at least one letter.")
    return cleaned


def new_key() -> str:
    """Generate a fresh random symmetric key."""
    return secrets.token_urlsafe(32)


def _is_digits(val: Any) -> bool:
    return isinstance(val, str) and bool(val) and val.isascii() and val.isdigit()


def make_code(d: dict) -> str:
    """Encode an invite dictionary as a brt1 invite code."""
    raw = json.dumps(d, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return f"brt1.{b64}"


def parse_code(code: str) -> dict:
    """Decode and validate a brt1 invite code without leaking its contents in errors."""
    if not isinstance(code, str):
        raise store.BridgeError(_CODE_ERROR)
    cleaned = "".join(code.split())
    if not cleaned.startswith("brt1."):
        raise store.BridgeError(_CODE_ERROR)
    b64 = cleaned[5:]
    if not b64:
        raise store.BridgeError(_CODE_ERROR)
    padded = b64 + "=" * (-len(b64) % 4)
    try:
        raw = base64.b64decode(padded.encode("ascii"), altchars=b"-_", validate=True)
        data = json.loads(raw.decode("utf-8"))
    except (binascii.Error, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        raise store.BridgeError(_CODE_ERROR) from None

    if not isinstance(data, dict):
        raise store.BridgeError(_CODE_ERROR)

    t = data.get("t")
    g = data.get("g")
    b = data.get("b")
    m = data.get("m")
    p = data.get("p")
    c = data.get("c")
    k = data.get("k")
    if not (isinstance(t, str) and t and isinstance(p, str) and p):
        raise store.BridgeError(_CODE_ERROR)
    if not (_is_digits(g) and _is_digits(b) and _is_digits(m)):
        raise store.BridgeError(_CODE_ERROR)

    try:
        team_name = check_name(data.get("T"), "team name")
        name = check_name(data.get("n"), "name")
        role = check_name(data.get("r"), "role")
    except store.BridgeError:
        raise store.BridgeError(_CODE_ERROR) from None

    expected_channels = {"team", slug(role)}
    if not isinstance(c, dict) or set(c.keys()) != expected_channels:
        raise store.BridgeError(_CODE_ERROR)
    if not all(_is_digits(v) for v in c.values()):
        raise store.BridgeError(_CODE_ERROR)

    if not isinstance(k, dict) or set(k.keys()) != expected_channels:
        raise store.BridgeError(_CODE_ERROR)
    for klist in k.values():
        if not isinstance(klist, list) or not klist:
            raise store.BridgeError(_CODE_ERROR)
        if not all(isinstance(item, str) and bool(item) for item in klist):
            raise store.BridgeError(_CODE_ERROR)

    return {
        "t": t,
        "g": g,
        "b": b,
        "m": m,
        "T": team_name,
        "n": name,
        "r": role,
        "c": {ch_name: ch_id for ch_name, ch_id in c.items()},
        "k": {ch_name: list(klist) for ch_name, klist in k.items()},
        "p": p,
    }


def pack(key: str, channel: str, author: str, body: dict) -> str:
    """Seal a message body for a channel and sender."""
    tag = f"t1:{channel}:{author}"
    payload = json.dumps(body, separators=(",", ":"), ensure_ascii=False)
    return "ab1." + wire.seal(key, tag, payload)


def pack_keys(personal: str, channel: str, author: str, to: str, keys: dict) -> str:
    """Seal a key-delivery message for one member using their personal key."""
    tag = f"t1:{channel}:{author}"
    payload = json.dumps({"k": "keys", "keys": keys}, separators=(",", ":"), ensure_ascii=False)
    return f"ab1k.{to}." + wire.seal(personal, tag, payload)


def unpack(keys: list[str], channel: str, author: str, text: str) -> dict | None:
    """Try opening an ab1./ab1k. message with candidate keys; never raises."""
    try:
        if not (isinstance(channel, str) and isinstance(author, str) and isinstance(text, str)):
            return None
        if text.startswith("ab1."):
            sealed = text[4:]
        elif text.startswith("ab1k."):
            rest = text[5:]
            dot = rest.find(".")
            if dot <= 0:
                return None
            sealed = rest[dot + 1 :]
        else:
            return None
        tag = f"t1:{channel}:{author}"
        for key in keys:
            if not isinstance(key, str) or not key:
                continue
            pt = wire.open_sealed(key, tag, sealed)
            if pt is not None:
                obj = json.loads(pt)
                return obj if isinstance(obj, dict) else None
        return None
    except Exception:
        return None


def member_list(state: dict) -> dict:
    """Build the member list message body from state."""
    members = {
        str(bid): {"name": info["name"], "role": info["role"]}
        for bid, info in state["members"].items()
    }
    return {"k": "members", "team": state["team"], "members": members}


def _bump_skipped(state: dict) -> None:
    state["skipped"] = state.get("skipped", 0) + 1


def _apply_members(state: dict, body: dict, my_id: str, mgr_id: str) -> bool:
    raw_team = body.get("team")
    raw_members = body.get("members")
    if not isinstance(raw_team, str) or not isinstance(raw_members, dict):
        return False
    try:
        check_name(raw_team, "team name")
        new_members: dict[str, dict[str, str]] = {}
        for bid, info in raw_members.items():
            if not _is_digits(bid) or not isinstance(info, dict):
                return False
            new_members[bid] = {
                "name": check_name(info.get("name"), "name"),
                "role": check_name(info.get("role"), "role"),
            }
    except store.BridgeError:
        return False
    state["members"] = new_members
    state["listed"] = (my_id == mgr_id) or (my_id in new_members)
    return True


def _apply_keys(state: dict, body: dict, my_role_slug: str) -> bool:
    if body.get("k") != "keys":
        return False
    new_keys = body.get("keys")
    if not isinstance(new_keys, dict):
        return False
    for ch_name, kval in new_keys.items():
        if not (isinstance(ch_name, str) and isinstance(kval, str) and kval):
            return False
    for ch_name in ("team", my_role_slug):
        if ch_name in new_keys:
            kval = new_keys[ch_name]
            klist = state["keys"].setdefault(ch_name, [])
            if kval not in klist:
                klist.insert(0, kval)
    return True


def _apply_msg(
    state: dict,
    msg: dict,
    raw_text: str,
    body: dict,
    my_id: str,
    mgr_id: str,
    my_role_slug: str,
) -> bool:
    to = body.get("to")
    text = body.get("text")
    if not isinstance(to, str) or not to or not isinstance(text, str):
        return False
    if not text or len(text) > _MAX_MSG_CHARS:
        return False

    sender = state["members"].get(msg["author"])
    if sender is None:
        return True

    if my_id == mgr_id:
        for_me = to == my_id or to == "everyone"
    else:
        for_me = to == my_id or to == my_role_slug or to == "everyone"

    if not for_me or not state.get("listed", False):
        return True

    digest = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()[:16]
    seen = state.setdefault("seen", [])
    if digest in seen:
        return True
    seen.append(digest)
    if len(seen) > _MAX_SEEN:
        del seen[:-_MAX_SEEN]

    state["inbox"].append(
        {
            "id": msg["id"],
            "from": sender["name"],
            "role": sender["role"],
            "to": to,
            "text": text,
            "ts": msg["ts"],
            "noticed": False,
        }
    )
    return True


def _process_messages(state: dict, channel_id: str, channel_slug: str, msgs: list[dict]) -> None:
    my_id = state["me"]["id"]
    mgr_id = state["manager"]
    is_manager = my_id == mgr_id
    my_role_slug = slug(state["me"]["role"])
    ab1k_prefix = f"ab1k.{my_id}."

    for msg in msgs:
        author = msg["author"]
        if author == my_id:
            continue
        text = msg["text"]
        if text is None:
            _bump_skipped(state)
            continue
        if not isinstance(text, str):
            _bump_skipped(state)
            continue

        if text.startswith("ab1k."):
            if is_manager or not text.startswith(ab1k_prefix) or author != mgr_id:
                continue
            personal = state.get("personal")
            body = unpack([personal] if isinstance(personal, str) else [], channel_id, author, text)
            if body is None or not _apply_keys(state, body, my_role_slug):
                _bump_skipped(state)
            continue

        if text.startswith("ab1."):
            if author != mgr_id and author not in state["members"]:
                continue
            body = unpack(state["keys"].get(channel_slug, []), channel_id, author, text)
            if body is None:
                _bump_skipped(state)
                continue
            kind = body.get("k")
            if kind == "members":
                if author == mgr_id and not _apply_members(state, body, my_id, mgr_id):
                    _bump_skipped(state)
            elif kind == "msg":
                if not _apply_msg(state, msg, text, body, my_id, mgr_id, my_role_slug):
                    _bump_skipped(state)
            else:
                _bump_skipped(state)


def sync(state: dict, timeout: float = 20.0) -> None:
    """Flush outbox, fetch role then team channel, process team then role, and save."""
    state.setdefault("seen", [])
    cursors = state.setdefault("cursors", {})
    bot = discord_api.Bot(state["token"])
    deadline = time.monotonic() + timeout
    bot.deadline = deadline

    pending_error: discord_api.DiscordError | None = None
    outbox = state.get("outbox", [])
    while outbox:
        ch_id, msg_text = outbox[0]
        try:
            bot.post(ch_id, msg_text)
        except discord_api.DiscordError as e:
            pending_error = e
            break
        outbox.pop(0)
        save(state)

    my_id = state["me"]["id"]
    is_manager = my_id == state["manager"]
    my_role_slug = slug(state["me"]["role"])
    team_ch = state["channels"]["team"]
    role_ch = None if is_manager else state["channels"].get(my_role_slug)

    role_msgs: list[dict] = []
    role_failed = False
    if role_ch and role_ch != team_ch:
        try:
            role_msgs, _ = bot.fetch_after(role_ch, cursors.get(role_ch, "0"), deadline)
        except discord_api.DiscordError as e:
            role_failed = True
            if pending_error is None:
                pending_error = e

    try:
        team_msgs, team_complete = bot.fetch_after(team_ch, cursors.get(team_ch, "0"), deadline)
    except discord_api.DiscordError as e:
        if e.status in (401, 403, 404):
            raise AccessLost(
                f"You no longer have access to team {state['team']}. "
                "The manager may have removed you or reset your bot's token."
            ) from None
        raise

    _process_messages(state, team_ch, "team", team_msgs)
    if team_msgs:
        cursors[team_ch] = team_msgs[-1]["id"]

    if team_complete and not role_failed and role_ch and role_ch != team_ch:
        _process_messages(state, role_ch, my_role_slug, role_msgs)
        if role_msgs:
            cursors[role_ch] = role_msgs[-1]["id"]

    state["synced_at"] = int(time.time())
    save(state)
    if pending_error is not None:
        raise pending_error
