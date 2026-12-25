"""Tests for server/discord_api.py and tests/fake_discord.py."""
from __future__ import annotations

import http.client
import io
import json
import time
import unittest
from unittest.mock import patch
import urllib.error

import server.discord_api as discord_api
import server.http_client as http_client
from server.discord_api import (
    MANAGER_PERMS,
    MEMBER_PERMS,
    Bot,
    DiscordError,
    has_message_content,
    install_url,
    missing_permissions,
)
from tests.fake_discord import FakeDiscord


class _FakeHTTPResponse:
    def __init__(self, body: bytes, status: int = 200, headers: dict[str, str] | None = None):
        self._buf = io.BytesIO(body)
        self.status = status
        self.headers = headers or {}

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def close(self) -> None:
        return None


def _http_error(code: int, body: bytes = b"{}", url: str = "https://discord.com/api/v10/x") -> urllib.error.HTTPError:
    return urllib.error.HTTPError(url, code, f"HTTP {code}", {}, io.BytesIO(body))


class TestDiscordApiFake(unittest.TestCase):
    def setUp(self) -> None:
        self.fake = FakeDiscord()
        self.fake.start()
        self.addCleanup(self.fake.stop)
        p = patch.object(discord_api, "API", self.fake.url)
        p.start()
        self.addCleanup(p.stop)

        self.mgr_tok = self.fake.add_bot("mgr", MANAGER_PERMS)
        self.mem_tok = self.fake.add_bot("mem", MEMBER_PERMS)
        self.mgr = Bot(self.mgr_tok)
        self.mem = Bot(self.mem_tok)
        self.mgr_id = self.mgr.me()["id"]
        self.mem_id = self.mem.me()["id"]
        self.guild_id = self.mgr.guilds()[0]["id"]
        self.channel_id = self.mgr.create_channel(self.guild_id, "team", [self.mgr_id, self.mem_id])

    def test_reads_messages_oldest_first_across_pages(self) -> None:
        posted = [self.mem.post(self.channel_id, f"msg-{i}") for i in range(250)]
        msgs, complete = self.mgr.fetch_after(self.channel_id, "0", time.monotonic() + 10.0)
        self.assertTrue(complete)
        self.assertEqual(len(msgs), 250)
        self.assertEqual([m["id"] for m in msgs], posted)
        self.assertEqual([m["text"] for m in msgs], [f"msg-{i}" for i in range(250)])
        self.assertTrue(all(m["author"] == self.mem_id for m in msgs))
        self.assertTrue(all(isinstance(m["ts"], int) and m["ts"] > 1_700_000_000 for m in msgs))

    def test_deadline_returns_what_it_has(self) -> None:
        for i in range(150):
            self.mem.post(self.channel_id, f"m-{i}")
        deadline = time.monotonic() + 0.15
        self.fake.before_get(
            f"/channels/{self.channel_id}/messages",
            lambda: time.sleep(0.25),
            count=1,
            skip=1,
        )
        msgs, complete = self.mgr.fetch_after(self.channel_id, "0", deadline)
        self.assertFalse(complete)
        self.assertEqual(len(msgs), 100)

    def test_long_text_goes_as_a_file(self) -> None:
        long_text = "x" * 2001
        mid = self.mem.post(self.channel_id, long_text)
        stored = self.fake.stored_messages(self.channel_id)
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["content"], "ab1f")
        self.assertEqual(len(stored[0]["attachments"]), 1)

        with patch.object(discord_api, "_file_host_ok", return_value=True):
            msgs, complete = self.mgr.fetch_after(self.channel_id, "0", time.monotonic() + 10.0)
        self.assertTrue(complete)
        self.assertEqual(len(msgs), 1)
        self.assertEqual(msgs[0]["id"], mid)
        self.assertEqual(msgs[0]["text"], long_text)

    def test_download_never_sends_the_bot_token(self) -> None:
        self.mem.post(self.channel_id, "y" * 2001)
        with patch.object(discord_api, "_file_host_ok", return_value=True):
            msgs, complete = self.mgr.fetch_after(self.channel_id, "0", time.monotonic() + 10.0)
        self.assertTrue(complete)
        self.assertEqual(msgs[0]["text"], "y" * 2001)

        att_reqs = [r for r in self.fake.requests if r["path"].startswith("/attachments/")]
        self.assertEqual(len(att_reqs), 1)
        lowered = {k.lower(): v for k, v in att_reqs[0]["headers"].items()}
        self.assertNotIn("authorization", lowered)
        self.assertIn("DiscordBot", lowered.get("user-agent", ""))

    def test_attachment_from_another_host_is_refused(self) -> None:
        att_bad_host = self.fake.add_attachment(
            self.channel_id,
            "a.txt",
            b"secret",
            url="https://evil.example.com/attachments/a.txt",
        )
        att_http = self.fake.add_attachment(
            self.channel_id,
            "b.txt",
            b"secret",
            url="http://cdn.discordapp.com/attachments/b.txt",
        )
        att_loopback = self.fake.add_attachment(self.channel_id, "c.txt", b"secret")
        self.fake.post_as_user(self.channel_id, content="ab1f", attachments=[att_bad_host])
        self.fake.post_as_user(self.channel_id, content="ab1f", attachments=[att_http])
        self.fake.post_as_user(self.channel_id, content="ab1f", attachments=[att_loopback])

        msgs, complete = self.mgr.fetch_after(self.channel_id, "0", time.monotonic() + 10.0)
        self.assertTrue(complete)
        self.assertEqual([m["text"] for m in msgs], [None, None, None])
        att_reqs = [r for r in self.fake.requests if r["path"].startswith("/attachments/")]
        self.assertEqual(att_reqs, [])

    def test_oversized_attachment_is_refused(self) -> None:
        over = 256 * 1024 + 1
        att_declared = self.fake.add_attachment(self.channel_id, "declared.txt", b"small", size=over)
        att_actual = self.fake.add_attachment(self.channel_id, "actual.txt", b"a" * over, size=10)
        self.fake.post_as_user(self.channel_id, content="ab1f", attachments=[att_declared])
        self.fake.post_as_user(self.channel_id, content="ab1f", attachments=[att_actual])

        with patch.object(discord_api, "_file_host_ok", return_value=True):
            msgs, complete = self.mgr.fetch_after(self.channel_id, "0", time.monotonic() + 10.0)
        self.assertTrue(complete)
        self.assertEqual([m["text"] for m in msgs], [None, None])

    def test_waits_when_rate_limited(self) -> None:
        self.fake.fail_next("POST", f"/channels/{self.channel_id}/messages", 429, count=1, body={"retry_after": 0.05})
        mid = self.mem.post(self.channel_id, "after-429")
        self.assertTrue(mid)
        stored = self.fake.stored_messages(self.channel_id)
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["content"], "after-429")

    def test_long_rate_limit_is_reported(self) -> None:
        self.fake.fail_next("POST", f"/channels/{self.channel_id}/messages", 429, count=1, body={"retry_after": 60})
        t0 = time.monotonic()
        with self.assertRaises(DiscordError) as ctx:
            self.mem.post(self.channel_id, "blocked")
        elapsed = time.monotonic() - t0
        self.assertLess(elapsed, 1.0)
        self.assertEqual(ctx.exception.status, 429)

    def test_retry_does_not_post_twice(self) -> None:
        self.fake.drop_next("POST", f"/channels/{self.channel_id}/messages", count=1, after_handling=True)
        mid = self.mem.post(self.channel_id, "once")
        stored = self.fake.stored_messages(self.channel_id)
        self.assertEqual(len(stored), 1)
        self.assertEqual(stored[0]["id"], mid)

    def test_mentions_are_switched_off(self) -> None:
        self.mem.post(self.channel_id, "@everyone hello")
        self.mem.post(self.channel_id, "z" * 2001)
        stored = self.fake.stored_messages(self.channel_id)
        self.assertEqual(len(stored), 2)
        for m in stored:
            self.assertEqual(m["allowed_mentions"], {"parse": []})

    def test_errors_never_contain_the_token(self) -> None:
        bad_token = "super_secret_bot_token_12345"
        bad_bot = Bot(bad_token)
        self.assertNotIn(bad_token, repr(bad_bot))

        # 401
        with self.assertRaises(DiscordError) as ctx401:
            bad_bot.me()
        self.assertEqual(ctx401.exception.status, 401)
        self.assertNotIn(bad_token, str(ctx401.exception))

        # 403 (bot without channel allow)
        other_tok = self.fake.add_bot("other", MEMBER_PERMS)
        other_bot = Bot(other_tok)
        self.assertNotIn(other_tok, repr(other_bot))
        with self.assertRaises(DiscordError) as ctx403:
            other_bot.post(self.channel_id, "nope")
        self.assertEqual(ctx403.exception.status, 403)
        self.assertNotIn(other_tok, str(ctx403.exception))

        # 500
        self.fake.fail_next("GET", "/users/@me", 500, count=1)
        with self.assertRaises(DiscordError) as ctx500:
            other_bot.me()
        self.assertEqual(ctx500.exception.status, 500)
        self.assertNotIn(other_tok, str(ctx500.exception))

        # 0 unreachable
        with patch.object(discord_api, "API", "http://127.0.0.1:1/api/v10"):
            with self.assertRaises(DiscordError) as ctx0:
                other_bot.me()
            self.assertEqual(ctx0.exception.status, 0)
            self.assertNotIn(other_tok, str(ctx0.exception))

    def test_fake_discord_overwrites_kick_intent_and_reset(self) -> None:
        # Manage Channels bot without allow overwrite still gets 403
        unlisted_mgr = Bot(self.fake.add_bot("mgr2", MANAGER_PERMS))
        with self.assertRaises(DiscordError) as ctx:
            unlisted_mgr.fetch_after(self.channel_id, "0", time.monotonic() + 5.0)
        self.assertEqual(ctx.exception.status, 403)

        # Grant allow overwrite and verify access works with MEMBER_PERMS
        self.mgr.allow(self.channel_id, unlisted_mgr.me()["id"])
        channels = self.mgr.request("GET", f"/guilds/{self.guild_id}/channels")
        ch = next(c for c in channels if c["id"] == self.channel_id)
        by_id = {o["id"]: o for o in ch["permission_overwrites"]}
        self.assertEqual(by_id[self.guild_id]["deny"], str(1 << 10))
        self.assertEqual(by_id[self.mem_id]["allow"], str(MEMBER_PERMS))
        self.assertEqual(by_id[unlisted_mgr.me()["id"]]["allow"], str(MEMBER_PERMS))
        msgs, complete = unlisted_mgr.fetch_after(self.channel_id, "0", time.monotonic() + 5.0)
        self.assertEqual(msgs, [])
        self.assertTrue(complete)

        # Intent off hides other authors' content/attachments
        no_intent_tok = self.fake.add_bot("blind", MEMBER_PERMS, intent=False)
        no_intent = Bot(no_intent_tok)
        self.mgr.allow(self.channel_id, no_intent.me()["id"])
        self.assertFalse(has_message_content(no_intent.app()))
        self.assertTrue(has_message_content(self.mgr.app()))
        self.mem.post(self.channel_id, "visible-only-with-intent")
        no_intent.post(self.channel_id, "own-message")
        seen, _ = no_intent.fetch_after(self.channel_id, "0", time.monotonic() + 5.0)
        self.assertEqual([m["text"] for m in seen], ["", "own-message"])

        # Kick removes bot from guild -> guilds() empty and channels give 403; 404 kick is ok
        self.assertTrue(self.mgr.in_guild(self.guild_id, self.mem_id))
        self.mgr.kick(self.guild_id, self.mem_id)
        self.assertFalse(self.mgr.in_guild(self.guild_id, self.mem_id))
        self.mgr.kick(self.guild_id, self.mem_id)  # 404 counts as done
        self.assertEqual(self.mem.guilds(), [])
        with self.assertRaises(DiscordError) as kicked_ctx:
            self.mem.post(self.channel_id, "after-kick")
        self.assertEqual(kicked_ctx.exception.status, 403)

        # reset_token makes old token 401
        self.fake.reset_token(self.mem_tok)
        with self.assertRaises(DiscordError) as reset_ctx:
            self.mem.me()
        self.assertEqual(reset_ctx.exception.status, 401)

    def test_disallow_removes_overwrite_and_404_is_done(self) -> None:
        self.mgr.disallow(self.channel_id, self.mem_id)
        with self.assertRaises(DiscordError) as ctx:
            self.mem.fetch_after(self.channel_id, "0", time.monotonic() + 5.0)
        self.assertEqual(ctx.exception.status, 403)

        # Calling disallow again or on unknown channel (404) counts as done
        self.mgr.disallow(self.channel_id, self.mem_id)
        self.mgr.disallow("999999999999999999", self.mem_id)

        # Missing Manage Roles returns 403
        with self.assertRaises(DiscordError) as ctx403:
            self.mem.disallow(self.channel_id, self.mgr_id)
        self.assertEqual(ctx403.exception.status, 403)


class TestDiscordApiUnit(unittest.TestCase):
    """Non-socket unit tests verifying discord_api logic in any environment."""

    def test_install_url(self) -> None:
        u = install_url("123456", "987654")
        self.assertIn("client_id=123456", u)
        self.assertIn("scope=bot", u)
        self.assertIn("permissions=101376", u)
        self.assertIn("guild_id=987654", u)

    def test_missing_permissions_uses_portal_names(self) -> None:
        missing = missing_permissions(MEMBER_PERMS, MANAGER_PERMS)
        self.assertEqual(set(missing), {"Manage Channels", "Manage Roles", "Kick Members"})
        self.assertEqual(missing_permissions(1 << 3, MANAGER_PERMS), [])
        self.assertEqual(missing_permissions(0, MEMBER_PERMS), ["View Channel", "Send Messages", "Attach Files", "Read Message History"])

    def test_has_message_content(self) -> None:
        self.assertFalse(has_message_content({"flags": 0}))
        self.assertTrue(has_message_content({"flags": 1 << 18}))
        self.assertTrue(has_message_content({"flags": 1 << 19}))

    def test_file_host_ok(self) -> None:
        self.assertTrue(discord_api._file_host_ok("https://cdn.discordapp.com/attachments/1/2/a.txt"))
        self.assertTrue(discord_api._file_host_ok("https://media.discordapp.net/attachments/1/2/a.txt"))
        self.assertFalse(discord_api._file_host_ok("http://cdn.discordapp.com/attachments/1/2/a.txt"))
        self.assertFalse(discord_api._file_host_ok("https://evil.com/attachments/1/2/a.txt"))
        self.assertFalse(discord_api._file_host_ok("https://evilcdn.discordapp.com/a.txt"))

    def test_repr_and_errors_hide_token(self) -> None:
        tok = "secret_tok_xyz"
        bot = Bot(tok)
        self.assertNotIn(tok, repr(bot))

        with patch("server.discord_api.relay_urlopen", side_effect=_http_error(401)):
            with self.assertRaises(DiscordError) as ctx:
                bot.me()
        self.assertEqual(ctx.exception.status, 401)
        self.assertIn("Developer Portal", str(ctx.exception))
        self.assertNotIn(tok, str(ctx.exception))

        with patch("server.discord_api.relay_urlopen", side_effect=_http_error(403)):
            with self.assertRaises(DiscordError) as ctx:
                bot.me()
        self.assertEqual(ctx.exception.status, 403)
        self.assertNotIn(tok, str(ctx.exception))

        with patch("server.discord_api.relay_urlopen", side_effect=urllib.error.URLError("down")):
            with self.assertRaises(DiscordError) as ctx:
                bot.me()
        self.assertEqual(ctx.exception.status, 0)
        self.assertIn("internet connection", str(ctx.exception))
        self.assertNotIn(tok, str(ctx.exception))

    def test_deadline_timeout_and_backoffs(self) -> None:
        bot = Bot("t")
        seen_calls: list[tuple[float, tuple[float, ...]]] = []

        def fake_open(req, timeout=0, backoffs=(), sleep_fn=time.sleep):
            t = timeout() if callable(timeout) else timeout
            seen_calls.append((t, tuple(backoffs)))
            return _FakeHTTPResponse(b'{"id": "1"}')

        with patch("server.discord_api.relay_urlopen", side_effect=fake_open):
            bot.me()
            bot.deadline = time.monotonic() + 0.3
            bot.me()

        self.assertEqual(seen_calls[0], (10.0, (0.5, 1.0)))
        self.assertLessEqual(seen_calls[1][0], 0.31)
        self.assertEqual(seen_calls[1][1], ())

        bot.deadline = time.monotonic() - 0.1
        with self.assertRaises(DiscordError) as ctx:
            bot.me()
        self.assertEqual(ctx.exception.status, 0)
        self.assertEqual(str(ctx.exception), "Discord took too long to answer.")

    def test_rate_limit_unit(self) -> None:
        bot = Bot("t", max_wait=5.0)
        calls = []

        def fake_open(req, timeout=0, backoffs=(), sleep_fn=time.sleep):
            calls.append(1)
            if len(calls) == 1:
                raise _http_error(429, b'{"retry_after": 0.01}')
            return _FakeHTTPResponse(b'{"id": "99"}')

        with patch("server.discord_api.relay_urlopen", side_effect=fake_open), patch("time.sleep") as slp:
            self.assertEqual(bot.me()["id"], "99")
            slp.assert_called_once_with(0.01)

        with patch("server.discord_api.relay_urlopen", side_effect=_http_error(429, b'{"retry_after": 60}')), \
             patch("time.sleep") as slp:
            with self.assertRaises(DiscordError) as ctx:
                bot.me()
            self.assertEqual(ctx.exception.status, 429)
            slp.assert_not_called()

    def test_fetch_after_unit_pagination_ts_and_attachments(self) -> None:
        bot = Bot("t")
        sf1 = str((1700000000 * 1000 - 1420070400000) << 22)
        sf2 = str(((1700000001 * 1000 - 1420070400000) << 22) | 1)
        sf3 = str(((1700000002 * 1000 - 1420070400000) << 22) | 2)

        page_msgs = [
            {
                "id": sf3,
                "author": {"id": "u3"},
                "content": "ab1f",
                "attachments": [{"url": "https://cdn.discordapp.com/a/3.txt", "size": 5}],
            },
            {
                "id": sf2,
                "author": {"id": "u2"},
                "content": "ab1f",
                "attachments": [{"url": "https://cdn.discordapp.com/a/2.txt", "size": 5}],
            },
            {
                "id": sf1,
                "author": {"id": "u1"},
                "content": "hi",
                "attachments": [],
            },
        ]

        def fake_open(req, timeout=0, backoffs=(), sleep_fn=time.sleep):
            url = req.full_url
            if "/messages" in url:
                return _FakeHTTPResponse(json.dumps(page_msgs).encode("utf-8"))
            if url.endswith("/2.txt"):
                return _FakeHTTPResponse(b"\xff\xfe")  # invalid UTF-8 -> None
            if url.endswith("/3.txt"):
                raise _http_error(503)  # 5xx stops there -> incomplete
            raise AssertionError(f"Unexpected URL {url}")

        with patch("server.discord_api.relay_urlopen", side_effect=fake_open):
            msgs, complete = bot.fetch_after("c1", "0", time.monotonic() + 5.0)
        self.assertFalse(complete)
        self.assertEqual(
            msgs,
            [
                {"id": sf1, "author": "u1", "text": "hi", "ts": 1700000000},
                {"id": sf2, "author": "u2", "text": None, "ts": 1700000001},
            ],
        )

    def test_app_endpoint_and_channel_overwrites_use_member_perms(self) -> None:
        bot = Bot("t")
        seen: list[tuple[str, str, dict | None]] = []

        def fake_open(req, timeout=0, backoffs=(), sleep_fn=time.sleep):
            body = json.loads(req.data.decode("utf-8")) if req.data else None
            seen.append((req.get_method(), req.full_url, body))
            if req.get_method() == "PUT":
                return _FakeHTTPResponse(b"", status=204)
            return _FakeHTTPResponse(b'{"id": "55"}')

        with patch("server.discord_api.relay_urlopen", side_effect=fake_open):
            bot.app()
            bot.create_channel("100", "team", ["11", "22", "11"])
            bot.allow("55", "33")

        self.assertEqual(seen[0][:2], ("GET", f"{discord_api.API}/applications/@me"))
        self.assertEqual(seen[1][:2], ("POST", f"{discord_api.API}/guilds/100/channels"))
        self.assertEqual(
            seen[1][2],
            {
                "name": "team",
                "type": 0,
                "permission_overwrites": [
                    {"id": "100", "type": 0, "allow": "0", "deny": str(1 << 10)},
                    {"id": "11", "type": 1, "allow": str(MEMBER_PERMS), "deny": "0"},
                    {"id": "22", "type": 1, "allow": str(MEMBER_PERMS), "deny": "0"},
                ],
            },
        )
        self.assertEqual(seen[2][:2], ("PUT", f"{discord_api.API}/channels/55/permissions/33"))
        self.assertEqual(seen[2][2], {"type": 1, "allow": str(MEMBER_PERMS), "deny": "0"})

    def test_download_attachment_408_429_stop_and_404_continues(self) -> None:
        bot = Bot("t")
        sf1 = str((1700000000 * 1000 - 1420070400000) << 22)
        sf2 = str(((1700000001 * 1000 - 1420070400000) << 22) | 1)

        for code in (408, 429):
            page_msgs = [
                {
                    "id": sf2,
                    "author": {"id": "u2"},
                    "content": "ab1f",
                    "attachments": [{"url": "https://cdn.discordapp.com/a/2.txt", "size": 5}],
                },
                {"id": sf1, "author": {"id": "u1"}, "content": "hi", "attachments": []},
            ]

            def fake_open(req, timeout=0, backoffs=(), sleep_fn=time.sleep, err_code=code):
                if "/messages" in req.full_url:
                    return _FakeHTTPResponse(json.dumps(page_msgs).encode("utf-8"))
                raise _http_error(err_code)

            with patch("server.discord_api.relay_urlopen", side_effect=fake_open):
                msgs, complete = bot.fetch_after("c1", "0", time.monotonic() + 5.0)
            self.assertFalse(complete)
            self.assertEqual(len(msgs), 1)
            self.assertEqual(msgs[0]["id"], sf1)

        page_404 = [
            {
                "id": sf1,
                "author": {"id": "u1"},
                "content": "ab1f",
                "attachments": [{"url": "https://cdn.discordapp.com/a/1.txt", "size": 5}],
            }
        ]

        def fake_open_404(req, timeout=0, backoffs=(), sleep_fn=time.sleep):
            if "/messages" in req.full_url:
                return _FakeHTTPResponse(json.dumps(page_404).encode("utf-8"))
            raise _http_error(404)

        with patch("server.discord_api.relay_urlopen", side_effect=fake_open_404):
            msgs, complete = bot.fetch_after("c1", "0", time.monotonic() + 5.0)
        self.assertTrue(complete)
        self.assertEqual(msgs, [{"id": sf1, "author": "u1", "text": None, "ts": 1700000000}])

    def test_fetch_after_later_page_errors(self) -> None:
        bot = Bot("t", max_wait=0.01)
        base_ms = 1700000000 * 1000 - 1420070400000
        page1 = [
            {"id": str((base_ms + i) << 22), "author": {"id": "u1"}, "content": f"m{i}", "attachments": []}
            for i in range(99, -1, -1)
        ]

        for make_err in (
            lambda: urllib.error.URLError("net down"),
            lambda: _http_error(429, b'{"retry_after": 60}'),
            lambda: _http_error(500),
        ):
            calls = []

            def fake_open(req, timeout=0, backoffs=(), sleep_fn=time.sleep, err_fn=make_err):
                calls.append(1)
                if len(calls) == 1:
                    return _FakeHTTPResponse(json.dumps(page1).encode("utf-8"))
                raise err_fn()

            with patch("server.discord_api.relay_urlopen", side_effect=fake_open):
                msgs, complete = bot.fetch_after("c1", "0", time.monotonic() + 10.0)
            self.assertFalse(complete)
            self.assertEqual(len(msgs), 100)

        for code in (401, 403, 404):
            calls = []

            def fake_open_fatal(req, timeout=0, backoffs=(), sleep_fn=time.sleep, err_code=code):
                calls.append(1)
                if len(calls) == 1:
                    return _FakeHTTPResponse(json.dumps(page1).encode("utf-8"))
                raise _http_error(err_code)

            with patch("server.discord_api.relay_urlopen", side_effect=fake_open_fatal):
                with self.assertRaises(DiscordError) as ctx:
                    bot.fetch_after("c1", "0", time.monotonic() + 10.0)
            self.assertEqual(ctx.exception.status, code)

        with patch("server.discord_api.relay_urlopen", side_effect=_http_error(500)):
            with self.assertRaises(DiscordError) as ctx:
                bot.fetch_after("c1", "0", time.monotonic() + 10.0)
        self.assertEqual(ctx.exception.status, 500)

    def test_disallow_unit_404_and_403(self) -> None:
        bot = Bot("t")
        seen: list[tuple[str, str]] = []

        def fake_ok(req, timeout=0, backoffs=(), sleep_fn=time.sleep):
            seen.append((req.get_method(), req.full_url))
            return _FakeHTTPResponse(b"", status=204)

        with patch("server.discord_api.relay_urlopen", side_effect=fake_ok):
            self.assertIsNone(bot.disallow("55", "33"))
        self.assertEqual(seen, [("DELETE", f"{discord_api.API}/channels/55/permissions/33")])

        with patch("server.discord_api.relay_urlopen", side_effect=_http_error(404)):
            self.assertIsNone(bot.disallow("55", "33"))

        with patch("server.discord_api.relay_urlopen", side_effect=_http_error(403)):
            with self.assertRaises(DiscordError) as ctx:
                bot.disallow("55", "33")
        self.assertEqual(ctx.exception.status, 403)

    def test_deadline_tolerance_005s(self) -> None:
        bot = Bot("t")
        now = [100.0]

        # Network/timeout failure within 0.05s of deadline -> "Discord took too long to answer."
        bot.deadline = 100.04
        with patch("server.discord_api.time.monotonic", side_effect=lambda: now[0]), \
             patch("server.discord_api.relay_urlopen", side_effect=TimeoutError("timed out")):
            with self.assertRaises(DiscordError) as ctx:
                bot.me()
        self.assertEqual(ctx.exception.status, 0)
        self.assertEqual(str(ctx.exception), "Discord took too long to answer.")

        # Network failure more than 0.05s before deadline -> "Could not reach Discord..."
        bot.deadline = 100.20
        with patch("server.discord_api.time.monotonic", side_effect=lambda: now[0]), \
             patch("server.discord_api.relay_urlopen", side_effect=urllib.error.URLError("down")):
            with self.assertRaises(DiscordError) as ctx2:
                bot.me()
        self.assertEqual(ctx2.exception.status, 0)
        self.assertEqual(str(ctx2.exception), "Could not reach Discord. Check the internet connection.")

        # 429 whose retry_after lands within 0.05s of deadline -> "Discord took too long to answer."
        bot.deadline = 100.53
        with patch("server.discord_api.time.monotonic", side_effect=lambda: now[0]), \
             patch("server.discord_api.relay_urlopen", side_effect=_http_error(429, b'{"retry_after": 0.5}')), \
             patch("server.discord_api.time.sleep") as slp:
            with self.assertRaises(DiscordError) as ctx429:
                bot.me()
        self.assertEqual(ctx429.exception.status, 0)
        self.assertEqual(str(ctx429.exception), "Discord took too long to answer.")
        slp.assert_not_called()

        # fetch_after failure with empty results within 0.05s of deadline -> returns ([], False)
        bot.deadline = None
        tick = [100.0]

        def fake_monotonic() -> float:
            val = tick[0]
            tick[0] += 0.01
            return val

        def fail_timeout(req, timeout=0, backoffs=(), sleep_fn=time.sleep):
            tick[0] = 100.97  # within 0.05s of 101.0 deadline
            raise TimeoutError("timed out")

        with patch("server.discord_api.time.monotonic", side_effect=fake_monotonic), \
             patch("server.discord_api.relay_urlopen", side_effect=fail_timeout):
            msgs, complete = bot.fetch_after("c1", "0", 101.0)
        self.assertEqual(msgs, [])
        self.assertFalse(complete)

    def test_relay_urlopen_evaluates_callable_timeout_per_attempt(self) -> None:
        seen_timeouts: list[float] = []
        values = iter([1.0, 0.25])

        class FakeOpener:
            def open(self, req, timeout=None):
                seen_timeouts.append(timeout)
                if len(seen_timeouts) == 1:
                    raise _http_error(503)
                return _FakeHTTPResponse(b"ok")

        with patch.object(http_client, "_OPENER", FakeOpener()):
            resp = http_client.relay_urlopen(
                "https://example.com",
                timeout=lambda: next(values),
                backoffs=(0.0,),
                sleep_fn=lambda _d: None,
            )
        resp.close()
        self.assertEqual(seen_timeouts, [1.0, 0.25])

    def test_retry_respects_deadline_budget_for_request_and_attachment(self) -> None:
        # Budget 1.0 s; the first attempt answers 503 after 0.4 s, the second hangs until its timeout.
        # A simulated clock keeps this independent of the speed of the machine.
        for path in ("request", "attachment"):
            with self.subTest(path=path):
                clock = [100.0]
                timeouts: list[float] = []

                def advance(seconds: float) -> None:
                    clock[0] += seconds

                class SlowThenHangOpener:
                    def open(self, req, timeout=None):
                        timeouts.append(timeout)
                        if len(timeouts) == 1:
                            advance(0.4)
                            raise _http_error(503)
                        advance(timeout)
                        raise TimeoutError("timed out")

                bot = Bot("t")
                with patch.object(http_client, "_OPENER", SlowThenHangOpener()), \
                        patch("time.monotonic", lambda: clock[0]), patch("time.sleep", advance):
                    if path == "request":
                        bot.deadline = 101.0
                        with self.assertRaises(DiscordError) as ctx:
                            bot.me()
                        self.assertEqual(ctx.exception.status, 0)
                    else:
                        att = {"url": "https://cdn.discordapp.com/a/1.txt", "size": 5}
                        self.assertEqual(bot._download_attachment(att, 101.0), (None, False))
                self.assertEqual(len(timeouts), 2)
                self.assertLessEqual(clock[0], 101.05)

    def test_retry_aborts_if_sleep_overshoots_deadline(self) -> None:
        for path in ("request", "attachment"):
            with self.subTest(path=path):
                clock = [100.0]
                timeouts: list[float] = []

                def advance(seconds: float) -> None:
                    clock[0] += seconds

                def slow_sleep(seconds: float) -> None:
                    clock[0] += seconds + 0.6

                class FailOnceOpener:
                    def open(self, req, timeout=None):
                        timeouts.append(timeout)
                        advance(0.1)
                        raise _http_error(503)

                bot = Bot("t")
                with patch.object(http_client, "_OPENER", FailOnceOpener()), \
                        patch("time.monotonic", lambda: clock[0]), patch("time.sleep", slow_sleep):
                    if path == "request":
                        bot.deadline = 101.0
                        with self.assertRaises(DiscordError) as ctx:
                            bot.me()
                        self.assertEqual(ctx.exception.status, 0)
                    else:
                        att = {"url": "https://cdn.discordapp.com/a/1.txt", "size": 5}
                        self.assertEqual(bot._download_attachment(att, 101.0), (None, False))
                self.assertEqual(len(timeouts), 1)

if __name__ == "__main__":
    unittest.main()
