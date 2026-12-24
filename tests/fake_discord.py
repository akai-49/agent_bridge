"""Loopback fake Discord REST v10 server for tests.

Python 3.9+ compatible, standard library only.
"""
from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import secrets
import socket
import threading
import time
from typing import Any, Callable
import urllib.parse

DISCORD_EPOCH_MS = 1420070400000
VIEW_CHANNEL = 1 << 10
SEND_MESSAGES = 1 << 11
READ_MESSAGE_HISTORY = 1 << 16
MANAGE_CHANNELS = 1 << 4
MANAGE_ROLES = 1 << 28
KICK_MEMBERS = 1 << 1
ADMINISTRATOR = 1 << 3
GATEWAY_MESSAGE_CONTENT_LIMITED = 1 << 19


def _parse_multipart(content_type: str, body: bytes) -> dict[str, tuple[dict[str, str], bytes]]:
    """Parse multipart/form-data without cgi (removed in Python 3.13)."""
    boundary = ""
    for part in content_type.split(";"):
        part = part.strip()
        if part.lower().startswith("boundary="):
            boundary = part.split("=", 1)[1].strip().strip('"')
            break
    if not boundary:
        return {}

    delim = ("--" + boundary).encode("ascii")
    chunks = body.split(delim)
    fields: dict[str, tuple[dict[str, str], bytes]] = {}
    for chunk in chunks[1:]:
        if chunk.startswith(b"--"):
            break
        if chunk.startswith(b"\r\n"):
            chunk = chunk[2:]
        if chunk.endswith(b"\r\n"):
            chunk = chunk[:-2]
        sep = chunk.find(b"\r\n\r\n")
        if sep == -1:
            continue
        raw_headers = chunk[:sep].decode("utf-8", errors="replace")
        payload = chunk[sep + 4 :]
        headers: dict[str, str] = {}
        for line in raw_headers.split("\r\n"):
            if ":" in line:
                k, v = line.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        disp = headers.get("content-disposition", "")
        name = ""
        filename = ""
        for item in disp.split(";"):
            item = item.strip()
            if item.startswith("name="):
                name = item.split("=", 1)[1].strip().strip('"')
            elif item.startswith("filename="):
                filename = item.split("=", 1)[1].strip().strip('"')
        if filename:
            headers["_filename"] = filename
        if name:
            fields[name] = (headers, payload)
    return fields


class _DiscordHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], handler_cls: type[BaseHTTPRequestHandler], fake: FakeDiscord):
        self.fake = fake
        super().__init__(server_address, handler_cls)


class _DiscordHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        return

    def _send_json(self, status: int, data: Any) -> None:
        raw = b"" if data is None else json.dumps(data).encode("utf-8")
        self.send_response(status)
        if data is not None:
            self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        self.end_headers()
        if raw:
            self.wfile.write(raw)

    def _send_bytes(self, status: int, data: bytes, content_type: str = "text/plain; charset=utf-8") -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Connection", "close")
        self.end_headers()
        if data:
            self.wfile.write(data)

    def _drop_connection(self) -> None:
        self.close_connection = True
        try:
            self.connection.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self.connection.close()
        except OSError:
            pass

    def _handle(self, method: str) -> None:
        fake: FakeDiscord = self.server.fake  # type: ignore[attr-defined]
        length = int(self.headers.get("Content-Length") or "0")
        raw_body = self.rfile.read(length) if length > 0 else b""

        parsed = urllib.parse.urlsplit(self.path)
        raw_path = parsed.path
        if raw_path == "/api/v10":
            norm_path = "/"
        elif raw_path.startswith("/api/v10/"):
            norm_path = raw_path[8:]
        else:
            norm_path = raw_path or "/"
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)

        headers_dict = {k: v for k, v in self.headers.items()}
        fake._record_request(method, norm_path, headers_dict, raw_body)

        if method == "GET":
            cb = fake._pop_before_get(norm_path)
            if cb is not None:
                cb()

        delay = fake._pop_delay(method, norm_path)
        if delay > 0:
            time.sleep(delay)

        fail_spec = fake._pop_fail(method, norm_path)
        if fail_spec is not None:
            status, body = fail_spec
            self._send_json(status, body if body is not None else {"message": f"Injected {status}"})
            return

        drop_after = fake._pop_drop(method, norm_path)
        if drop_after is False:
            self._drop_connection()
            return

        status, resp_body, is_bytes = fake._dispatch(method, norm_path, query, headers_dict, raw_body)
        if drop_after is True:
            self._drop_connection()
            return

        if is_bytes:
            self._send_bytes(status, resp_body)
        else:
            self._send_json(status, resp_body)

    def do_GET(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        self._handle("POST")

    def do_PUT(self) -> None:
        self._handle("PUT")

    def do_DELETE(self) -> None:
        self._handle("DELETE")


class FakeDiscord:
    """In-memory loopback Discord API v10 server for unit and integration tests."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._server: _DiscordHTTPServer | None = None
        self._thread: threading.Thread | None = None
        self.port: int = 0

        self._last_ms = 0
        self._seq = 0
        self._next_id_counter = 1000

        self._bots: dict[str, dict[str, Any]] = {}
        self._tokens: dict[str, str] = {}
        self._guilds: dict[str, dict[str, Any]] = {}
        self._channels: dict[str, dict[str, Any]] = {}
        self._attachments: dict[tuple[str, str, str], bytes] = {}
        self._nonces: dict[tuple[str, str, str], dict[str, Any]] = {}

        self._fails: list[dict[str, Any]] = []
        self._drops: list[dict[str, Any]] = []
        self._delays: list[dict[str, Any]] = []
        self._before_gets: list[dict[str, Any]] = []
        self.requests: list[dict[str, Any]] = []

        self.default_guild = self.add_guild("Team Guild")

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/api/v10"

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def start(self) -> FakeDiscord:
        if self._server is not None:
            return self
        self._server = _DiscordHTTPServer(("127.0.0.1", 0), _DiscordHandler, self)
        self.port = int(self._server.server_address[1])
        self._thread = threading.Thread(
            target=lambda: self._server.serve_forever(poll_interval=0.05),  # type: ignore[union-attr]
            daemon=True,
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        srv = self._server
        self._server = None
        if srv is not None:
            srv.shutdown()
            srv.server_close()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def __enter__(self) -> FakeDiscord:
        return self.start()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()

    def _next_snowflake(self) -> str:
        with self._lock:
            now_ms = int(time.time() * 1000)
            if now_ms < self._last_ms:
                now_ms = self._last_ms
            if now_ms == self._last_ms:
                self._seq += 1
            else:
                self._last_ms = now_ms
                self._seq = 0
            sf = ((now_ms - DISCORD_EPOCH_MS) << 22) | (self._seq & 0x3FFFFF)
            return str(sf)

    def _next_entity_id(self) -> str:
        with self._lock:
            self._next_id_counter += 1
            return str(900000000000000000 + self._next_id_counter)

    def add_guild(self, name: str = "Guild") -> str:
        with self._lock:
            gid = self._next_entity_id()
            self._guilds[gid] = {"id": gid, "name": name, "members": {}, "channels": []}
            return gid

    def add_bot(
        self,
        name: str,
        perms: int = 101376,
        intent: bool = True,
        guild: str | None = None,
        in_guild: bool = True,
    ) -> str:
        with self._lock:
            bid = self._next_entity_id()
            token = f"fake_{bid}_{secrets.token_hex(8)}"
            self._bots[bid] = {"id": bid, "name": name, "intent": intent, "token": token}
            self._tokens[token] = bid
            if in_guild:
                gid = guild or self.default_guild
                self._guilds[gid]["members"][bid] = int(perms)
            return token

    def bot_id(self, token: str) -> str:
        with self._lock:
            return self._tokens[token]

    def reset_token(self, bot: Any) -> str:
        with self._lock:
            bid = self._resolve_bot_id(bot)
            old_tok = self._bots[bid]["token"]
            self._tokens.pop(old_tok, None)
            new_tok = f"fake_{bid}_{secrets.token_hex(8)}"
            self._bots[bid]["token"] = new_tok
            self._tokens[new_tok] = bid
            return new_tok

    def set_intent(self, bot: Any, intent: bool) -> None:
        with self._lock:
            bid = self._resolve_bot_id(bot)
            self._bots[bid]["intent"] = bool(intent)

    def kick_bot(self, guild: str, bot: Any) -> None:
        with self._lock:
            bid = self._resolve_bot_id(bot)
            self._guilds[guild]["members"].pop(bid, None)

    kick = kick_bot

    def _resolve_bot_id(self, bot: Any) -> str:
        if isinstance(bot, str):
            if bot in self._bots:
                return bot
            if bot in self._tokens:
                return self._tokens[bot]
        tok = getattr(bot, "_token", None)
        if isinstance(tok, str) and tok in self._tokens:
            return self._tokens[tok]
        raise KeyError(f"Unknown bot reference: {bot!r}")

    def add_attachment(
        self,
        channel: str,
        filename: str,
        data: bytes,
        url: str | None = None,
        size: int | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            att_id = self._next_entity_id()
            self._attachments[(channel, att_id, filename)] = data
            att_url = url if url is not None else f"{self.base_url}/attachments/{channel}/{att_id}/{filename}"
            return {
                "id": att_id,
                "filename": filename,
                "size": len(data) if size is None else size,
                "url": att_url,
            }

    def post_as_user(
        self,
        channel: str,
        content: str = "",
        author_id: str = "999999000000000001",
        username: str = "human",
        attachments: list[dict[str, Any]] | None = None,
    ) -> str:
        with self._lock:
            ch = self._channels[channel]
            mid = self._next_snowflake()
            msg = {
                "id": mid,
                "channel_id": channel,
                "author": {"id": author_id, "username": username, "bot": False},
                "content": content,
                "attachments": list(attachments or []),
            }
            ch["messages"].append(msg)
            return mid

    def stored_messages(self, channel: str) -> list[dict[str, Any]]:
        with self._lock:
            return [json.loads(json.dumps(m)) for m in self._channels[channel]["messages"]]

    def fail_next(
        self,
        method: str,
        path_prefix: str,
        status: int,
        count: int = 1,
        body: dict[str, Any] | None = None,
    ) -> None:
        with self._lock:
            self._fails.append(
                {
                    "method": method.upper(),
                    "prefix": path_prefix,
                    "status": status,
                    "count": count,
                    "body": body,
                }
            )

    def drop_next(
        self,
        method: str,
        path_prefix: str,
        count: int = 1,
        after_handling: bool = True,
    ) -> None:
        with self._lock:
            self._drops.append(
                {
                    "method": method.upper(),
                    "prefix": path_prefix,
                    "count": count,
                    "after": after_handling,
                }
            )

    def delay_next(self, method: str, path_prefix: str, seconds: float, count: int = 1) -> None:
        with self._lock:
            self._delays.append(
                {
                    "method": method.upper(),
                    "prefix": path_prefix,
                    "seconds": float(seconds),
                    "count": count,
                }
            )

    def before_get(
        self,
        path_prefix: str,
        callback: Callable[[], None],
        count: int = 1,
        skip: int = 0,
    ) -> None:
        with self._lock:
            self._before_gets.append(
                {
                    "prefix": path_prefix,
                    "callback": callback,
                    "count": count,
                    "skip": skip,
                }
            )

    def _record_request(self, method: str, path: str, headers: dict[str, str], body: bytes) -> None:
        with self._lock:
            self.requests.append(
                {
                    "method": method,
                    "path": path,
                    "headers": headers,
                    "body": body,
                }
            )

    def _pop_before_get(self, path: str) -> Callable[[], None] | None:
        with self._lock:
            for item in self._before_gets:
                if path.startswith(item["prefix"]) and item["count"] > 0:
                    if item["skip"] > 0:
                        item["skip"] -= 1
                        return None
                    item["count"] -= 1
                    return item["callback"]
            return None

    def _pop_delay(self, method: str, path: str) -> float:
        with self._lock:
            for item in self._delays:
                if item["method"] == method and path.startswith(item["prefix"]) and item["count"] > 0:
                    item["count"] -= 1
                    return item["seconds"]
            return 0.0

    def _pop_fail(self, method: str, path: str) -> tuple[int, dict[str, Any] | None] | None:
        with self._lock:
            for item in self._fails:
                if item["method"] == method and path.startswith(item["prefix"]) and item["count"] > 0:
                    item["count"] -= 1
                    return item["status"], item["body"]
            return None

    def _pop_drop(self, method: str, path: str) -> bool | None:
        with self._lock:
            for item in self._drops:
                if item["method"] == method and path.startswith(item["prefix"]) and item["count"] > 0:
                    item["count"] -= 1
                    return bool(item["after"])
            return None

    def _auth_bot(self, headers: dict[str, str]) -> dict[str, Any] | None:
        auth = ""
        for k, v in headers.items():
            if k.lower() == "authorization":
                auth = v
                break
        if not auth.startswith("Bot "):
            return None
        token = auth[4:]
        bid = self._tokens.get(token)
        if bid is None:
            return None
        return self._bots[bid]

    def _can_view(self, bot_id: str, ch: dict[str, Any]) -> bool:
        guild = self._guilds.get(ch["guild_id"])
        if guild is None or bot_id not in guild["members"]:
            return False
        base = guild["members"][bot_id]
        if base & ADMINISTRATOR:
            return True

        has_view = bool(base & VIEW_CHANNEL)
        overwrites = ch["overwrites"]
        everyone = next((o for o in overwrites if str(o["id"]) == ch["guild_id"]), None)
        if everyone is not None:
            if int(everyone.get("deny", 0)) & VIEW_CHANNEL:
                has_view = False
            elif int(everyone.get("allow", 0)) & VIEW_CHANNEL:
                has_view = True

        member = next((o for o in overwrites if str(o["id"]) == bot_id), None)
        if member is not None:
            if int(member.get("allow", 0)) & VIEW_CHANNEL:
                has_view = True
            elif int(member.get("deny", 0)) & VIEW_CHANNEL:
                has_view = False

        return has_view

    def _dispatch(
        self,
        method: str,
        path: str,
        query: dict[str, list[str]],
        headers: dict[str, str],
        raw_body: bytes,
    ) -> tuple[int, Any, bool]:
        with self._lock:
            parts = [p for p in path.split("/") if p]

            if method == "GET" and len(parts) == 4 and parts[0] == "attachments":
                key = (parts[1], parts[2], urllib.parse.unquote(parts[3]))
                if key not in self._attachments:
                    return 404, {"message": "Not Found"}, False
                return 200, self._attachments[key], True

            bot = self._auth_bot(headers)
            if bot is None:
                return 401, {"message": "401: Unauthorized"}, False
            bid = bot["id"]

            if method == "GET" and parts == ["users", "@me"]:
                return 200, {"id": bid, "username": bot["name"], "bot": True}, False

            if method == "GET" and parts == ["applications", "@me"]:
                flags = GATEWAY_MESSAGE_CONTENT_LIMITED if bot["intent"] else 0
                return 200, {"id": bid, "name": bot["name"], "flags": flags}, False

            if method == "GET" and parts == ["users", "@me", "guilds"]:
                out = []
                for gid, g in self._guilds.items():
                    if bid in g["members"]:
                        out.append(
                            {
                                "id": gid,
                                "name": g["name"],
                                "permissions": str(g["members"][bid]),
                            }
                        )
                return 200, out, False

            if len(parts) == 4 and parts[0] == "guilds" and parts[2] == "members":
                gid, target_id = parts[1], parts[3]
                g = self._guilds.get(gid)
                if g is None or bid not in g["members"]:
                    return 403, {"message": "Missing Access"}, False
                if method == "GET":
                    if target_id not in g["members"]:
                        return 404, {"message": "Unknown Member"}, False
                    tb = self._bots[target_id]
                    return 200, {"user": {"id": target_id, "username": tb["name"], "bot": True}}, False
                if method == "DELETE":
                    perms = g["members"][bid]
                    if not (perms & (KICK_MEMBERS | ADMINISTRATOR)):
                        return 403, {"message": "Missing Permissions"}, False
                    if target_id not in g["members"]:
                        return 404, {"message": "Unknown Member"}, False
                    del g["members"][target_id]
                    return 204, None, False

            if len(parts) == 3 and parts[0] == "guilds" and parts[2] == "channels":
                gid = parts[1]
                g = self._guilds.get(gid)
                if g is None or bid not in g["members"]:
                    return 403, {"message": "Missing Access"}, False
                if method == "GET":
                    out = [
                        {
                            "id": ch["id"],
                            "name": ch["name"],
                            "type": 0,
                            "permission_overwrites": list(ch["overwrites"]),
                        }
                        for ch in self._channels.values()
                        if ch["guild_id"] == gid
                    ]
                    return 200, out, False
                if method == "POST":
                    perms = g["members"][bid]
                    if not (perms & (MANAGE_CHANNELS | ADMINISTRATOR)):
                        return 403, {"message": "Missing Permissions"}, False
                    body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
                    cid = self._next_entity_id()
                    overwrites = [
                        {
                            "id": str(o["id"]),
                            "type": int(o.get("type", 0)),
                            "allow": str(o.get("allow", "0")),
                            "deny": str(o.get("deny", "0")),
                        }
                        for o in body.get("permission_overwrites", [])
                    ]
                    ch = {
                        "id": cid,
                        "guild_id": gid,
                        "name": body["name"],
                        "overwrites": overwrites,
                        "messages": [],
                    }
                    self._channels[cid] = ch
                    g["channels"].append(cid)
                    return 201, {"id": cid, "name": ch["name"], "type": 0, "permission_overwrites": overwrites}, False

            if method in ("PUT", "DELETE") and len(parts) == 4 and parts[0] == "channels" and parts[2] == "permissions":
                cid, target_id = parts[1], parts[3]
                ch = self._channels.get(cid)
                if ch is None:
                    return 404, {"message": "Unknown Channel"}, False
                g = self._guilds.get(ch["guild_id"])
                if g is None or bid not in g["members"]:
                    return 403, {"message": "Missing Access"}, False
                perms = g["members"][bid]
                if not (perms & (MANAGE_ROLES | ADMINISTRATOR)):
                    return 403, {"message": "Missing Permissions"}, False
                ch["overwrites"] = [o for o in ch["overwrites"] if str(o["id"]) != str(target_id)]
                if method == "PUT":
                    body = json.loads(raw_body.decode("utf-8")) if raw_body else {}
                    ch["overwrites"].append(
                        {
                            "id": str(target_id),
                            "type": int(body.get("type", 1)),
                            "allow": str(body.get("allow", "0")),
                            "deny": str(body.get("deny", "0")),
                        }
                    )
                return 204, None, False

            if len(parts) == 3 and parts[0] == "channels" and parts[2] == "messages":
                cid = parts[1]
                ch = self._channels.get(cid)
                if ch is None:
                    return 404, {"message": "Unknown Channel"}, False
                g = self._guilds.get(ch["guild_id"])
                if g is None or bid not in g["members"] or not self._can_view(bid, ch):
                    return 403, {"message": "Missing Access"}, False
                perms = g["members"][bid]

                if method == "GET":
                    if not (perms & (READ_MESSAGE_HISTORY | ADMINISTRATOR)):
                        return 403, {"message": "Missing Permissions"}, False
                    after = int((query.get("after") or ["0"])[0] or "0")
                    limit = min(100, max(1, int((query.get("limit") or ["50"])[0])))
                    matched = [m for m in ch["messages"] if int(m["id"]) > after]
                    matched.sort(key=lambda m: int(m["id"]))
                    page = list(reversed(matched[:limit]))
                    out = []
                    for m in page:
                        copy = json.loads(json.dumps(m))
                        if not bot["intent"] and copy["author"]["id"] != bid:
                            copy["content"] = ""
                            copy["attachments"] = []
                        out.append(copy)
                    return 200, out, False

                if method == "POST":
                    if not (perms & (SEND_MESSAGES | ADMINISTRATOR)):
                        return 403, {"message": "Missing Permissions"}, False
                    ct = ""
                    for k, v in headers.items():
                        if k.lower() == "content-type":
                            ct = v
                            break
                    attachments: list[dict[str, Any]] = []
                    if ct.lower().startswith("multipart/form-data"):
                        fields = _parse_multipart(ct, raw_body)
                        pj_raw = fields.get("payload_json", ({}, b"{}"))[1]
                        payload = json.loads(pj_raw.decode("utf-8"))
                        if "files[0]" in fields:
                            fhdrs, fdata = fields["files[0]"]
                            fname = fhdrs.get("_filename", "file.txt")
                            attachments.append(self.add_attachment(cid, fname, fdata))
                    else:
                        payload = json.loads(raw_body.decode("utf-8")) if raw_body else {}

                    content = payload.get("content", "")
                    if len(content) > 2000:
                        return 400, {"message": "Invalid Form Body", "code": 50035}, False

                    nonce = payload.get("nonce")
                    if payload.get("enforce_nonce") and nonce is not None:
                        nkey = (cid, bid, str(nonce))
                        if nkey in self._nonces:
                            return 200, json.loads(json.dumps(self._nonces[nkey])), False

                    mid = self._next_snowflake()
                    msg = {
                        "id": mid,
                        "channel_id": cid,
                        "author": {"id": bid, "username": bot["name"], "bot": True},
                        "content": content,
                        "attachments": attachments,
                        "allowed_mentions": payload.get("allowed_mentions"),
                        "nonce": nonce,
                    }
                    ch["messages"].append(msg)
                    if payload.get("enforce_nonce") and nonce is not None:
                        self._nonces[(cid, bid, str(nonce))] = msg
                    return 200, json.loads(json.dumps(msg)), False

            return 404, {"message": "Not Found"}, False
