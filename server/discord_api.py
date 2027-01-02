"""Minimal Discord REST v10 client for agent-bridge team mode.

Python 3.9+ compatible, standard library only.
"""
from __future__ import annotations

import http.client
import json
import re
import secrets
import ssl
import time
from typing import Any, Callable
import urllib.error
import urllib.parse
import urllib.request

from server.http_client import relay_urlopen
from server.store import BridgeError

API = "https://discord.com/api/v10"
MEMBER_PERMS = 101376
MANAGER_PERMS = 268536850

USER_AGENT = "DiscordBot (https://github.com/AgencyBee/agent_bridge, 0.4.0)"
DISCORD_EPOCH_MS = 1420070400000
MAX_CONTENT_CHARS = 2000
MAX_FILE_BYTES = 256 * 1024
MARKER = "ab1f"

_VIEW_CHANNEL = 1 << 10
_ADMINISTRATOR = 1 << 3
_MESSAGE_CONTENT_FLAGS = (1 << 18) | (1 << 19)
_RETRY_BACKOFFS: tuple[float, ...] = (0.5, 1.0)
_DEADLINE_TOLERANCE = 0.05  # Windows monotonic clock ticks every ~16 ms
_FILE_HOSTS = frozenset({"cdn.discordapp.com", "media.discordapp.net"})

_PERMISSION_NAMES: tuple[tuple[int, str], ...] = (
    (1 << 10, "View Channel"),
    (1 << 11, "Send Messages"),
    (1 << 15, "Attach Files"),
    (1 << 16, "Read Message History"),
    (1 << 4, "Manage Channels"),
    (1 << 28, "Manage Roles"),
    (1 << 1, "Kick Members"),
)


class DiscordError(BridgeError):
    """Error returned by Discord or raised when Discord cannot be reached."""

    def __init__(self, status: int, message: str) -> None:
        self.status = status
        super().__init__(message)


def _file_host_ok(url: str) -> bool:
    """Return True if url is HTTPS on Discord's attachment CDN."""
    if not isinstance(url, str) or not url:
        return False
    parsed = urllib.parse.urlsplit(url)
    host = (parsed.hostname or "").lower()
    return parsed.scheme == "https" and host in _FILE_HOSTS


def has_message_content(app: dict) -> bool:
    """Return True if the Discord application has Message Content intent enabled."""
    flags = int(app.get("flags", 0) or 0)
    return bool(flags & _MESSAGE_CONTENT_FLAGS)


def missing_permissions(have: int, need: int) -> list[str]:
    """Return Developer Portal permission names present in need but missing in have."""
    if have & _ADMINISTRATOR:
        return []
    missing = need & ~have
    names: list[str] = []
    for bit, name in _PERMISSION_NAMES:
        if missing & bit:
            names.append(name)
            missing &= ~bit
    if missing:
        for shift in range(64):
            bit = 1 << shift
            if missing & bit:
                names.append(f"Permission 0x{bit:x}")
    return names


def install_url(app_id: str, guild: str) -> str:
    """Build the OAuth2 bot invite URL for a member bot in a guild."""
    qs = urllib.parse.urlencode(
        {
            "client_id": app_id,
            "scope": "bot",
            "permissions": MEMBER_PERMS,
            "guild_id": guild,
        }
    )
    return f"https://discord.com/oauth2/authorize?{qs}"


def _parse_retry_after(raw: bytes, headers: Any) -> float:
    """Extract rate-limit retry_after seconds from Discord 429 response."""
    try:
        data = json.loads(raw.decode("utf-8"))
        if isinstance(data, dict) and "retry_after" in data:
            return max(0.0, float(data["retry_after"]))
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError, TypeError):
        pass
    if headers is not None:
        val = headers.get("Retry-After")
        if val is not None:
            try:
                return max(0.0, float(val))
            except (ValueError, TypeError):
                pass
    return 1.0


def _encode_multipart(payload: dict[str, Any], filename: str, content: bytes) -> tuple[bytes, str]:
    """Encode payload_json and files[0] as multipart/form-data."""
    boundary = f"----agentbridge{secrets.token_hex(12)}"
    payload_bytes = json.dumps(payload).encode("utf-8")
    b_bound = boundary.encode("ascii")
    body = b"".join(
        [
            b"--", b_bound, b"\r\n",
            b'Content-Disposition: form-data; name="payload_json"\r\n',
            b"Content-Type: application/json\r\n\r\n",
            payload_bytes, b"\r\n",
            b"--", b_bound, b"\r\n",
            f'Content-Disposition: form-data; name="files[0]"; filename="{filename}"\r\n'.encode("utf-8"),
            b"Content-Type: text/plain; charset=utf-8\r\n\r\n",
            content, b"\r\n",
            b"--", b_bound, b"--\r\n",
        ]
    )
    return body, f"multipart/form-data; boundary={boundary}"


def _snowflake_ts(msg_id: str) -> int:
    """Compute Unix timestamp in whole seconds from a Discord snowflake ID."""
    return ((int(msg_id) >> 22) + DISCORD_EPOCH_MS) // 1000


_TOKEN_RE = re.compile(r"[!-~]+")


class Bot:
    """Discord REST v10 bot client."""

    def __init__(self, token: str, max_wait: float = 5.0) -> None:
        self._token = token
        self.max_wait = max_wait
        self.deadline: float | None = None

    def __repr__(self) -> str:
        return f"Bot(max_wait={self.max_wait!r})"

    def _deadline_opts(
        self,
        timeout: float,
        deadline: float | None = None,
    ) -> tuple[float | Callable[[], float], tuple[float, ...], Callable[[float], None]]:
        eff = self.deadline if deadline is None else deadline
        if eff is None:
            return timeout, _RETRY_BACKOFFS, time.sleep
        remaining = eff - time.monotonic()
        if remaining <= 0:
            raise DiscordError(0, "Discord took too long to answer.") from None

        def _req_timeout() -> float:
            rem = eff - time.monotonic()
            if rem <= 0:
                raise DiscordError(0, "Discord took too long to answer.")
            return max(0.05, min(timeout, rem))

        backoffs = tuple(b for b in _RETRY_BACKOFFS if b + 0.25 < remaining)

        def _sleep(delay: float) -> None:
            if time.monotonic() + delay >= eff - _DEADLINE_TOLERANCE:
                raise DiscordError(0, "Discord took too long to answer.")
            time.sleep(delay)

        return _req_timeout, backoffs, _sleep

    def _request(
        self,
        method: str,
        path: str,
        data: bytes | None = None,
        content_type: str | None = None,
        timeout: float = 10.0,
    ) -> Any:
        if not _TOKEN_RE.fullmatch(self._token):
            # http.client would put the whole token into its own error text
            raise DiscordError(
                401,
                "Discord rejected the bot token. Reset it in the Developer Portal and try again.",
            )
        url = f"{API}{path}"
        headers = {
            "Authorization": f"Bot {self._token}",
            "User-Agent": USER_AGENT,
            "Accept": "application/json",
        }
        if content_type:
            headers["Content-Type"] = content_type
        req = urllib.request.Request(url, data=data, headers=headers, method=method)

        attempt_429 = 0
        while True:
            req_timeout, backoffs, sleep_fn = self._deadline_opts(timeout)
            try:
                resp = relay_urlopen(req, timeout=req_timeout, backoffs=backoffs, sleep_fn=sleep_fn)
                try:
                    status = getattr(resp, "status", 200)
                    raw = resp.read()
                finally:
                    resp.close()
                if status == 204 or not raw.strip():
                    return None
                try:
                    return json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    raise DiscordError(
                        status, f"Discord returned an invalid response (HTTP {status})."
                    ) from None
            except urllib.error.HTTPError as e:
                try:
                    err_raw = e.read()
                except Exception:
                    err_raw = b""
                finally:
                    try:
                        e.close()
                    except Exception:
                        pass
                if e.code == 401:
                    raise DiscordError(
                        401,
                        "Discord rejected the bot token. Reset it in the Developer Portal and try again.",
                    ) from None
                if e.code == 403:
                    raise DiscordError(
                        403,
                        "The bot is not allowed to do this in Discord.",
                    ) from None
                if e.code == 429:
                    # ponytail: reacts to 429 only; read X-RateLimit headers if teams grow past ~50
                    retry_after = _parse_retry_after(err_raw, e.headers)
                    if retry_after > self.max_wait or attempt_429 >= 5:
                        raise DiscordError(
                            429,
                            f"Discord rate limited the request (HTTP 429; retry after {retry_after:.1f}s).",
                        ) from None
                    if self.deadline is not None:
                        remaining = self.deadline - time.monotonic()
                        if remaining <= _DEADLINE_TOLERANCE or retry_after >= remaining - _DEADLINE_TOLERANCE:
                            raise DiscordError(0, "Discord took too long to answer.") from None
                    time.sleep(retry_after)
                    attempt_429 += 1
                    continue
                raise DiscordError(e.code, f"Discord returned an error (HTTP {e.code}).") from None
            except (
                urllib.error.URLError,
                ConnectionError,
                TimeoutError,
                OSError,
                http.client.HTTPException,
            ) as e:
                if isinstance(getattr(e, "reason", e), ssl.SSLCertVerificationError):
                    raise DiscordError(
                        0,
                        "Python on this computer cannot check secure connections. On a Mac with Python from "
                        "python.org, open Applications > Python and run Install Certificates.command.",
                    ) from None
                if self.deadline is not None and time.monotonic() >= self.deadline - _DEADLINE_TOLERANCE:
                    raise DiscordError(0, "Discord took too long to answer.") from None
                raise DiscordError(0, "Could not reach Discord. Check the internet connection.") from None

    def request(
        self,
        method: str,
        path: str,
        body: dict | None = None,
        timeout: float = 10.0,
    ) -> Any:
        """Send an authenticated JSON request to Discord."""
        data = None if body is None else json.dumps(body).encode("utf-8")
        content_type = None if body is None else "application/json"
        return self._request(method, path, data=data, content_type=content_type, timeout=timeout)

    def me(self) -> dict:
        """Return the bot user object."""
        return self.request("GET", "/users/@me")

    def app(self) -> dict:
        """Return the bot application object."""
        return self.request("GET", "/applications/@me")

    def guilds(self) -> list[dict]:
        """Return guilds the bot belongs to, with id, name, and int permissions."""
        data = self.request("GET", "/users/@me/guilds")
        return [
            {
                "id": str(g["id"]),
                "name": g["name"],
                "permissions": int(g.get("permissions", 0)),
            }
            for g in data
        ]

    def in_guild(self, guild: str, bot_id: str) -> bool:
        """Return True if bot_id is a member of guild."""
        try:
            self.request("GET", f"/guilds/{guild}/members/{bot_id}")
            return True
        except DiscordError as e:
            if e.status == 404:
                return False
            raise

    def create_channel(self, guild: str, name: str, allow: list[str]) -> str:
        """Create a private text channel denying @everyone and allowing listed bot IDs."""
        seen: set[str] = set()
        overwrites: list[dict[str, Any]] = [
            {"id": str(guild), "type": 0, "allow": "0", "deny": str(_VIEW_CHANNEL)}
        ]
        for bid in allow:
            sbid = str(bid)
            if sbid not in seen:
                seen.add(sbid)
                overwrites.append(
                    {"id": sbid, "type": 1, "allow": str(MEMBER_PERMS), "deny": "0"}
                )
        resp = self.request(
            "POST",
            f"/guilds/{guild}/channels",
            body={"name": name, "type": 0, "permission_overwrites": overwrites},
        )
        return str(resp["id"])

    def channel_names(self, guild: str) -> list[str]:
        """Return channel names in a guild."""
        data = self.request("GET", f"/guilds/{guild}/channels")
        return [str(ch["name"]) for ch in data]

    def allow(self, channel: str, bot_id: str) -> None:
        """Allow bot_id to view and use a channel."""
        self.request(
            "PUT",
            f"/channels/{channel}/permissions/{bot_id}",
            body={"type": 1, "allow": str(MEMBER_PERMS), "deny": "0"},
        )

    def disallow(self, channel: str, bot_id: str) -> None:
        """Remove bot_id's permission overwrite from a channel; 404 counts as done."""
        try:
            self.request("DELETE", f"/channels/{channel}/permissions/{bot_id}")
        except DiscordError as e:
            if e.status == 404:
                return
            raise

    def kick(self, guild: str, bot_id: str) -> None:
        """Remove bot_id from guild; 404 counts as already removed."""
        try:
            self.request("DELETE", f"/guilds/{guild}/members/{bot_id}")
        except DiscordError as e:
            if e.status == 404:
                return
            raise

    def post(self, channel: str, text: str) -> str:
        """Post text to channel, uploading as an attachment when over 2,000 characters."""
        nonce = secrets.token_hex(12)
        base_payload: dict[str, Any] = {
            "nonce": nonce,
            "enforce_nonce": True,
            "allowed_mentions": {"parse": []},
        }
        if len(text) <= MAX_CONTENT_CHARS:
            base_payload["content"] = text
            resp = self.request("POST", f"/channels/{channel}/messages", body=base_payload)
        else:
            base_payload["content"] = MARKER
            body, ctype = _encode_multipart(base_payload, "message.txt", text.encode("utf-8"))
            resp = self._request(
                "POST", f"/channels/{channel}/messages", data=body, content_type=ctype
            )
        return str(resp["id"])

    def _download_attachment(self, att: dict[str, Any], deadline: float) -> tuple[str | None, bool]:
        """Download an attachment for an ab1f message.

        Returns (text, should_continue). Refused attachments yield (None, True);
        network failures, 408/429/5xx responses, or expired deadlines yield (None, False).
        """
        url = att.get("url", "")
        if not _file_host_ok(url):
            return None, True
        declared = att.get("size")
        if declared is not None:
            try:
                if int(declared) > MAX_FILE_BYTES:
                    return None, True
            except (ValueError, TypeError):
                return None, True

        try:
            req_timeout, backoffs, sleep_fn = self._deadline_opts(10.0, deadline=deadline)
        except DiscordError:
            return None, False

        req = urllib.request.Request(url, method="GET", headers={"User-Agent": USER_AGENT})
        try:
            resp = relay_urlopen(req, timeout=req_timeout, backoffs=backoffs, sleep_fn=sleep_fn)
            try:
                hdr_len = resp.headers.get("Content-Length") if getattr(resp, "headers", None) else None
                if hdr_len is not None:
                    try:
                        if int(hdr_len) > MAX_FILE_BYTES:
                            return None, True
                    except (ValueError, TypeError):
                        pass
                raw = resp.read(MAX_FILE_BYTES + 1)
            finally:
                resp.close()
            if len(raw) > MAX_FILE_BYTES:
                return None, True
            try:
                return raw.decode("utf-8"), True
            except UnicodeDecodeError:
                return None, True
        except urllib.error.HTTPError as e:
            try:
                e.close()
            except Exception:
                pass
            if e.code in (408, 429) or e.code >= 500:
                return None, False
            return None, True
        except (
            DiscordError,
            urllib.error.URLError,
            ConnectionError,
            TimeoutError,
            OSError,
            http.client.HTTPException,
        ):
            return None, False

    def fetch_after(self, channel: str, after: str, deadline: float) -> tuple[list[dict], bool]:
        """Fetch messages after a message ID oldest-first until end or deadline."""
        prev_deadline = self.deadline
        eff_deadline = deadline if prev_deadline is None else min(prev_deadline, deadline)
        self.deadline = eff_deadline
        results: list[dict] = []
        cursor = str(after)
        try:
            while True:
                if time.monotonic() >= eff_deadline:
                    return results, False
                q_after = urllib.parse.quote(cursor, safe="")
                try:
                    raw_page = self.request("GET", f"/channels/{channel}/messages?after={q_after}&limit=100")
                except DiscordError as e:
                    if results and (e.status in (0, 429) or e.status >= 500):
                        return results, False
                    if e.status == 0 and time.monotonic() >= eff_deadline - _DEADLINE_TOLERANCE:
                        return results, False
                    raise

                if not raw_page:
                    return results, True

                page = list(reversed(raw_page))
                page.sort(key=lambda m: int(m["id"]))

                for msg in page:
                    mid = str(msg["id"])
                    author_obj = msg.get("author") or {}
                    author_id = str(author_obj.get("id", ""))
                    content = msg.get("content", "")
                    attachments = msg.get("attachments") or []

                    if content == MARKER and len(attachments) == 1:
                        text, ok = self._download_attachment(attachments[0], eff_deadline)
                        if not ok:
                            return results, False
                    else:
                        text = content

                    results.append(
                        {
                            "id": mid,
                            "author": author_id,
                            "text": text,
                            "ts": _snowflake_ts(mid),
                        }
                    )

                if len(raw_page) < 100:
                    return results, True

                cursor = str(page[-1]["id"])
                if time.monotonic() >= eff_deadline - _DEADLINE_TOLERANCE:
                    return results, False
        finally:
            self.deadline = prev_deadline
