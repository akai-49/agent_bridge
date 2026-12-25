"""Tests for server/team.py and tests/team_helpers.py."""
from __future__ import annotations

import base64
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

import server.discord_api as discord_api
from server.discord_api import DiscordError
from server.store import BridgeError
import server.team as team
import server.wire as wire
from tests.fake_discord import FakeDiscord
from tests.team_helpers import acting_as, make_team

CODE = {
    "t": "tok_secret_123",
    "g": "111222333",
    "b": "444555666",
    "m": "777888999",
    "T": "Acme",
    "n": "Ravi",
    "r": "Developer",
    "c": {"team": "1001", "developer": "1002"},
    "k": {"team": ["k_team_1"], "developer": ["k_dev_1"]},
    "p": "p_ravi_1",
}


class _FakeSyncBot:
    """In-memory mock of discord_api.Bot for non-socket unit tests."""

    def __init__(
        self,
        post_fn=None,
        fetch_fn=None,
    ) -> None:
        self.deadline: float | None = None
        self.post_fn = post_fn
        self.fetch_fn = fetch_fn
        self.posted: list[tuple[str, str]] = []
        self.fetched: list[tuple[str, str, float]] = []

    def post(self, channel: str, text: str) -> str:
        self.posted.append((channel, text))
        if self.post_fn is not None:
            return self.post_fn(channel, text)
        return "9001"

    def fetch_after(self, channel: str, after: str, deadline: float) -> tuple[list[dict], bool]:
        self.fetched.append((channel, after, deadline))
        if self.fetch_fn is not None:
            return self.fetch_fn(channel, after, deadline)
        return [], True


class TestTeamUnit(unittest.TestCase):
    """Non-socket unit tests for server/team.py."""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="ab_team_unit_"))
        self.addCleanup(shutil.rmtree, self.tmp, True)

    def test_slug_and_check_name_hindi_and_unicode(self) -> None:
        self.assertEqual(team.slug("Developer"), "developer")
        self.assertEqual(team.slug("  Dev / Ops!! "), "dev-ops")
        self.assertEqual(team.slug("QA_Lead"), "qa-lead")
        self.assertEqual(team.slug("डेवलपर"), "डेवलपर")
        self.assertNotEqual(team.slug("मिल"), team.slug("मल"))
        self.assertEqual(team.slug("e\u0301quipe"), team.slug("équipe"))

        self.assertEqual(team.check_name("  Ravi   Kumar  ", "name"), "Ravi Kumar")
        self.assertEqual(team.check_name("क\u200cख\u200dग", "name"), "क\u200cख\u200dग")
        self.assertEqual(team.check_name("e\u0301", "name"), "é")
        self.assertEqual(team.check_name("a" * 40, "name"), "a" * 40)

        for bad in ("", "   ", "12345", "---", "a" * 41, "a\nb", "a\tb", "a\x00b", "a\u202eb", 123):
            with self.assertRaises(BridgeError):
                team.check_name(bad, "name")  # type: ignore[arg-type]

    def test_code_survives_chat_formatting(self) -> None:
        code = team.make_code(CODE)
        messy = "  " + "\n ".join(code[i : i + 60] for i in range(0, len(code), 60)) + "\n"
        self.assertEqual(team.parse_code(messy), CODE)

    def test_make_code_compact_utf8_and_extra_fields_ignored(self) -> None:
        hi_code = dict(CODE, T="टीम", n="रवि", r="डेवलपर", c={"team": "1001", "डेवलपर": "1002"}, k={"team": ["k1"], "डेवलपर": ["k2"]})
        encoded = team.make_code(hi_code)
        self.assertTrue(encoded.startswith("brt1."))
        b64 = encoded[5:]
        raw = base64.urlsafe_b64decode((b64 + "=" * (-len(b64) % 4)).encode("ascii")).decode("utf-8")
        self.assertNotIn("\\u", raw)
        self.assertNotIn(": ", raw)
        self.assertEqual(team.parse_code(encoded), hi_code)

        extra = dict(CODE, future_field="ignored", nested={"a": 1})
        self.assertEqual(team.parse_code(team.make_code(extra)), CODE)

    def test_cut_off_code_says_so(self) -> None:
        for bad in (team.make_code(CODE)[:-20], "brt1.", "brg1.a.b.c.d", "hello"):
            with self.assertRaisesRegex(BridgeError, "incomplete or not a team invite code") as e:
                team.parse_code(bad)
            self.assertNotIn(CODE["t"], str(e.exception))
            self.assertNotIn(CODE["p"], str(e.exception))

    def test_parse_code_validates_fields_without_leaking(self) -> None:
        bad_cases = [
            [],
            {k: v for k, v in CODE.items() if k != "p"},
            dict(CODE, t=""),
            dict(CODE, g="abc"),
            dict(CODE, b=""),
            dict(CODE, m="12x"),
            dict(CODE, T="   "),
            dict(CODE, n="123"),
            dict(CODE, r="a\nb"),
            dict(CODE, c={"team": "1001"}),
            dict(CODE, c={"team": "1001", "developer": "notdigits"}),
            dict(CODE, k={"team": ["k1"], "other": ["k2"]}),
            dict(CODE, k={"team": [], "developer": ["k2"]}),
            dict(CODE, k={"team": [""], "developer": ["k2"]}),
            dict(CODE, k={"team": [123], "developer": ["k2"]}),
            dict(CODE, p=""),
        ]
        for bad_obj in bad_cases:
            raw = json.dumps(bad_obj, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
            bad_str = "brt1." + base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
            with self.assertRaises(BridgeError) as ctx:
                team.parse_code(bad_str)
            self.assertNotIn(CODE["t"], str(ctx.exception))
            self.assertNotIn(CODE["p"], str(ctx.exception))

    def test_message_does_not_open_in_another_channel_or_from_another_bot(self) -> None:
        text = team.pack("k1", "10", "7", {"k": "msg"})
        self.assertEqual(team.unpack(["k0", "k1"], "10", "7", text), {"k": "msg"})
        self.assertIsNone(team.unpack(["k1"], "11", "7", text))
        self.assertIsNone(team.unpack(["k1"], "10", "8", text))

    def test_unpack_never_raises_including_deep_json(self) -> None:
        deep_json = "[" * 2500 + "]" * 2500
        sealed_deep = "ab1." + wire.seal("k1", "t1:10:7", deep_json)
        self.assertIsNone(team.unpack(["k1"], "10", "7", sealed_deep))

        sealed_list = "ab1." + wire.seal("k1", "t1:10:7", "[1,2,3]")
        self.assertIsNone(team.unpack(["k1"], "10", "7", sealed_list))

        for bad in ("", "hello", "ab1.", "ab1.e1.bad", None, 123):
            self.assertIsNone(team.unpack(["k1"], "10", "7", bad))  # type: ignore[arg-type]

        kt = team.pack_keys("p1", "10", "7", "99", {"team": "k2"})
        self.assertEqual(team.unpack(["p1"], "10", "7", kt), {"k": "keys", "keys": {"team": "k2"}})

    def test_load_missing_damaged_untouched_and_lock_outside_team_dir(self) -> None:
        with acting_as(self.tmp):
            self.assertEqual(team.team_path(), self.tmp / "team" / "team.json")
            self.assertIsNone(team.load())

            p = team.team_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            for payload in ("{not json", "[1, 2]", '{"v": 2}', '{"v": true}'):
                p.write_text(payload, encoding="utf-8")
                with self.assertRaises(BridgeError) as ctx:
                    team.load()
                expected_msg = (
                    f"The team file on this laptop is damaged: {p}. "
                    "If you have a backup of it, put the backup back. "
                    f'If not, run python3 "{team._cli_path()}" leave in a terminal, then ask your manager for a new invite code.'
                )
                self.assertEqual(str(ctx.exception), expected_msg)
                self.assertEqual(p.read_text(encoding="utf-8"), payload)

            with team.team_lock(timeout=1.0):
                self.assertTrue((self.tmp / "team.lock").exists())
                self.assertFalse((self.tmp / "team" / "team.lock").exists())

    def test_sync_unit_outbox_failures_deadlines_and_partial_fetches(self) -> None:
        state = {
            "v": 1,
            "team": "Acme",
            "guild": "1",
            "manager": "10",
            "token": "tok_ravi",
            "me": {"id": "20", "name": "Ravi", "role": "Developer"},
            "personal": "p_ravi",
            "channels": {"team": "100", "developer": "200"},
            "keys": {"team": ["kt1"], "developer": ["kd1"]},
            "members": {"10": {"name": "Meera", "role": "Manager"}, "20": {"name": "Ravi", "role": "Developer"}},
            "cursors": {},
            "listed": True,
            "inbox": [],
            "outbox": [["100", "first"], ["100", "second"], ["100", "third"]],
            "skipped": 0,
            "synced_at": 0,
            "seen": [],
        }

        def post_fn(ch: str, txt: str) -> str:
            if txt == "second":
                raise DiscordError(500, "boom")
            return "901"

        t_msg = team.pack("kt1", "100", "10", {"k": "msg", "to": "everyone", "text": "hello team"})

        def fetch_fn(ch: str, after: str, deadline: float):
            if ch == "100":
                return [{"id": "501", "author": "10", "text": t_msg, "ts": 1000}], True
            return [], True

        bot_instance = _FakeSyncBot(post_fn=post_fn, fetch_fn=fetch_fn)
        with acting_as(self.tmp), patch.object(discord_api, "Bot", return_value=bot_instance) as bot_cls:
            team.save(state)
            with self.assertRaises(DiscordError):
                team.sync(state, timeout=15.0)
            bot_cls.assert_called_once_with("tok_ravi")
            self.assertIsNotNone(bot_instance.deadline)
            self.assertEqual(bot_instance.fetched[0][0], "200")
            self.assertEqual(bot_instance.fetched[1][0], "100")
            self.assertEqual(bot_instance.fetched[0][2], bot_instance.deadline)

            saved = team.load()
            assert saved is not None
            self.assertEqual(saved["outbox"], [["100", "second"], ["100", "third"]])
            self.assertEqual(len(saved["inbox"]), 1)
            self.assertEqual(saved["inbox"][0]["text"], "hello team")
            self.assertEqual(saved["cursors"]["100"], "501")

    def test_sync_unit_incomplete_team_skips_role_and_role_fail_delivers_team(self) -> None:
        base_state = {
            "v": 1,
            "team": "Acme",
            "guild": "1",
            "manager": "10",
            "token": "tok_ravi",
            "me": {"id": "20", "name": "Ravi", "role": "Developer"},
            "personal": "p_ravi",
            "channels": {"team": "100", "developer": "200"},
            "keys": {"team": ["kt1"], "developer": ["kd1"]},
            "members": {"10": {"name": "Meera", "role": "Manager"}, "20": {"name": "Ravi", "role": "Developer"}},
            "cursors": {},
            "listed": True,
            "inbox": [],
            "outbox": [],
            "skipped": 0,
            "synced_at": 0,
            "seen": [],
        }
        t_msg = team.pack("kt1", "100", "10", {"k": "msg", "to": "everyone", "text": "team msg"})
        r_msg = team.pack("kd1", "200", "10", {"k": "msg", "to": "developer", "text": "role msg"})

        # Case 1: incomplete team fetch leaves role messages for next sync
        st1 = json.loads(json.dumps(base_state))
        bot1 = _FakeSyncBot(
            fetch_fn=lambda ch, after, dl: (
                ([{"id": "601", "author": "10", "text": r_msg, "ts": 1000}], True)
                if ch == "200"
                else ([{"id": "501", "author": "10", "text": t_msg, "ts": 1000}], False)
            )
        )
        with acting_as(self.tmp), patch.object(discord_api, "Bot", return_value=bot1):
            team.sync(st1)
            self.assertEqual([m["text"] for m in st1["inbox"]], ["team msg"])
            self.assertEqual(st1["cursors"].get("100"), "501")
            self.assertNotIn("200", st1["cursors"])
            self.assertGreater(st1["synced_at"], 0)

        # Case 1b: incomplete empty team fetch keeps outbox flush, leaves synced_at unset, raises DiscordError(0)
        st_slow = json.loads(json.dumps(base_state))
        st_slow["outbox"] = [["100", "flushed"]]
        bot_slow = _FakeSyncBot(fetch_fn=lambda ch, after, dl: ([], False) if ch == "100" else ([], True))
        with acting_as(self.tmp), patch.object(discord_api, "Bot", return_value=bot_slow):
            team.save(st_slow)
            with self.assertRaises(DiscordError) as ctx_slow:
                team.sync(st_slow)
            self.assertEqual(ctx_slow.exception.status, 0)
            self.assertEqual(str(ctx_slow.exception), "Discord took too long to answer.")
            self.assertEqual(st_slow["synced_at"], 0)
            saved_slow = team.load()
            assert saved_slow is not None
            self.assertEqual(saved_slow["outbox"], [])
            self.assertEqual(saved_slow["synced_at"], 0)

        # Case 2: role channel fetch error still delivers team messages and raises at end
        st2 = json.loads(json.dumps(base_state))

        def fetch_role_fail(ch: str, after: str, dl: float):
            if ch == "200":
                raise DiscordError(503, "role down")
            return [{"id": "501", "author": "10", "text": t_msg, "ts": 1000}], True

        bot2 = _FakeSyncBot(fetch_fn=fetch_role_fail)
        with acting_as(self.tmp), patch.object(discord_api, "Bot", return_value=bot2):
            with self.assertRaises(DiscordError) as ctx:
                team.sync(st2)
            self.assertEqual(ctx.exception.status, 503)
            saved = team.load()
            assert saved is not None
            self.assertEqual([m["text"] for m in saved["inbox"]], ["team msg"])
            self.assertEqual(saved["cursors"].get("100"), "501")

        # Case 3: team channel 500 leaves nothing half processed
        st3 = json.loads(json.dumps(base_state))

        def fetch_team_fail(ch: str, after: str, dl: float):
            if ch == "200":
                return [{"id": "601", "author": "10", "text": r_msg, "ts": 1000}], True
            raise DiscordError(500, "team down")

        bot3 = _FakeSyncBot(fetch_fn=fetch_team_fail)
        with acting_as(self.tmp), patch.object(discord_api, "Bot", return_value=bot3):
            with self.assertRaises(DiscordError):
                team.sync(st3)
            self.assertEqual(st3["inbox"], [])
            self.assertEqual(st3["cursors"], {})

    def test_sync_unit_seen_dedup_skipped_rules_and_manager_filters(self) -> None:
        state = {
            "v": 1,
            "team": "Acme",
            "guild": "1",
            "manager": "10",
            "token": "tok_ravi",
            "me": {"id": "20", "name": "Ravi", "role": "Developer"},
            "personal": "p_ravi",
            "channels": {"team": "100", "developer": "200"},
            "keys": {"team": ["kt1"], "developer": ["kd1"]},
            "members": {
                "10": {"name": "Meera", "role": "Manager"},
                "20": {"name": "Ravi", "role": "Developer"},
                "30": {"name": "Asha", "role": "Tester"},
            },
            "cursors": {},
            "listed": True,
            "inbox": [],
            "outbox": [],
            "skipped": 0,
            "synced_at": 0,
            "seen": [],
        }
        dup_sealed = team.pack("kt1", "100", "30", {"k": "msg", "to": "20", "text": "ping"})
        oversized = team.pack("kt1", "100", "30", {"k": "msg", "to": "20", "text": "x" * 20001})
        empty_msg = team.pack("kt1", "100", "30", {"k": "msg", "to": "20", "text": ""})
        bad_list = team.pack("kt1", "100", "10", {"k": "members", "team": "Acme", "members": {"10": {"name": "bad\nname", "role": "Manager"}}})
        other_ab1k = team.pack_keys("p_asha", "100", "10", "30", {"team": "kt2"})
        bad_my_ab1k = "ab1k.20.e1.bad"
        for_asha = team.pack("kt1", "100", "10", {"k": "msg", "to": "30", "text": "only for asha"})

        msgs = [
            {"id": "1", "author": "20", "text": None, "ts": 100},          # own None -> ignored
            {"id": "2", "author": "30", "text": None, "ts": 101},          # other None -> skipped (1)
            {"id": "3", "author": "30", "text": dup_sealed, "ts": 102},    # delivered
            {"id": "4", "author": "30", "text": dup_sealed, "ts": 103},    # repeated -> ignored, not skipped
            {"id": "5", "author": "30", "text": oversized, "ts": 104},     # >20000 -> skipped (2)
            {"id": "6", "author": "30", "text": empty_msg, "ts": 105},     # empty -> skipped (3)
            {"id": "7", "author": "10", "text": bad_list, "ts": 106},      # invalid member list -> skipped (4)
            {"id": "8", "author": "10", "text": other_ab1k, "ts": 107},    # other ab1k -> not counted
            {"id": "9", "author": "10", "text": bad_my_ab1k, "ts": 108},   # unopened ab1k -> not counted
            {"id": "10", "author": "10", "text": for_asha, "ts": 109},     # not for me -> not counted
        ]

        bot = _FakeSyncBot(fetch_fn=lambda ch, after, dl: (msgs, True) if ch == "100" else ([], True))
        with acting_as(self.tmp), patch.object(discord_api, "Bot", return_value=bot):
            team.sync(state)
        self.assertEqual(len(state["inbox"]), 1)
        self.assertEqual(state["inbox"][0]["text"], "ping")
        self.assertEqual(state["inbox"][0]["from"], "Asha")
        self.assertEqual(state["inbox"][0]["role"], "Tester")
        self.assertEqual(state["inbox"][0]["to"], "20")
        self.assertIs(state["inbox"][0]["noticed"], False)
        self.assertEqual(state["skipped"], 4)
        self.assertEqual(len(state["seen"]), 1)
        self.assertEqual(len(state["members"]), 3)

    def test_sync_unit_access_lost_ab1k_manager_and_seen_cap(self) -> None:
        base = {
            "v": 1,
            "team": "Acme",
            "guild": "1",
            "manager": "10",
            "token": "tok_ravi",
            "me": {"id": "20", "name": "Ravi", "role": "Developer"},
            "personal": "p_ravi",
            "channels": {"team": "100", "developer": "200"},
            "keys": {"team": ["kt1"], "developer": ["kd1"]},
            "members": {"10": {"name": "Meera", "role": "Manager"}, "20": {"name": "Ravi", "role": "Developer"}},
            "cursors": {},
            "listed": True,
            "inbox": [],
            "outbox": [],
            "skipped": 0,
            "synced_at": 0,
            "seen": [],
        }
        with acting_as(self.tmp):
            team.save(base)
            if os.name != "nt":
                self.assertEqual(team.team_path().stat().st_mode & 0o777, 0o600)

            for code in (401, 403, 404):
                def fail_team(ch: str, after: str, dl: float, c: int = code):
                    if ch == "100":
                        raise DiscordError(c, "denied")
                    return [], True

                with patch.object(discord_api, "Bot", return_value=_FakeSyncBot(fetch_fn=fail_team)):
                    with self.assertRaises(team.AccessLost) as ctx:
                        team.sync(json.loads(json.dumps(base)))
                    self.assertIn("Acme", str(ctx.exception))
                    self.assertTrue(team.team_path().exists())

        # ab1k key rotation for member: accepts team + own role slug, ignores duplicate and other roles
        st_mem = json.loads(json.dumps(base))
        k_msg = team.pack_keys("p_ravi", "100", "10", "20", {"team": "kt1", "developer": "kd2", "tester": "kx"})
        bot_mem = _FakeSyncBot(
            fetch_fn=lambda ch, after, dl: ([{"id": "1", "author": "10", "text": k_msg, "ts": 100}], True) if ch == "100" else ([], True)
        )
        with acting_as(self.tmp), patch.object(discord_api, "Bot", return_value=bot_mem):
            team.sync(st_mem)
        self.assertEqual(st_mem["keys"]["team"], ["kt1"])
        self.assertEqual(st_mem["keys"]["developer"], ["kd2", "kd1"])
        self.assertNotIn("tester", st_mem["keys"])
        self.assertEqual(st_mem["skipped"], 0)

        # Manager ignores ab1k and "manager" as to value; fetches team channel only
        st_mgr = json.loads(json.dumps(base))
        st_mgr["me"] = {"id": "10", "name": "Meera", "role": "Manager"}
        st_mgr["personal"] = None
        mgr_k = team.pack_keys("p_ravi", "100", "20", "10", {"team": "kt_rogue"})
        to_mgr_role = team.pack("kt1", "100", "20", {"k": "msg", "to": "manager", "text": "bad wire to"})
        to_mgr_id = team.pack("kt1", "100", "20", {"k": "msg", "to": "10", "text": "good wire to"})
        bot_mgr = _FakeSyncBot(
            fetch_fn=lambda ch, after, dl: (
                [
                    {"id": "1", "author": "20", "text": mgr_k, "ts": 100},
                    {"id": "2", "author": "20", "text": to_mgr_role, "ts": 101},
                    {"id": "3", "author": "20", "text": to_mgr_id, "ts": 102},
                ],
                True,
            )
        )
        with acting_as(self.tmp), patch.object(discord_api, "Bot", return_value=bot_mgr):
            team.sync(st_mgr)
        self.assertEqual(len(bot_mgr.fetched), 1)
        self.assertEqual(bot_mgr.fetched[0][0], "100")
        self.assertEqual([m["text"] for m in st_mgr["inbox"]], ["good wire to"])
        self.assertEqual(st_mgr["keys"]["team"], ["kt1"])
        self.assertEqual(st_mgr["skipped"], 0)
        self.assertEqual(
            team.member_list(st_mgr),
            {"k": "members", "team": "Acme", "members": st_mgr["members"]},
        )

        # seen caps at 200 items
        st_cap = json.loads(json.dumps(base))
        many = [
            {"id": str(i + 1), "author": "10", "text": team.pack("kt1", "100", "10", {"k": "msg", "to": "20", "text": f"m{i}"}), "ts": 100}
            for i in range(210)
        ]
        bot_cap = _FakeSyncBot(fetch_fn=lambda ch, after, dl: (many, True) if ch == "100" else ([], True))
        with acting_as(self.tmp), patch.object(discord_api, "Bot", return_value=bot_cap):
            team.sync(st_cap)
        self.assertEqual(len(st_cap["inbox"]), 210)
        self.assertEqual(len(st_cap["seen"]), 200)

    def test_sync_unit_ab1k_unopened_not_skipped_invalid_opened_skipped(self) -> None:
        state = {
            "v": 1,
            "team": "Acme",
            "guild": "1",
            "manager": "10",
            "token": "tok_ravi",
            "me": {"id": "20", "name": "Ravi", "role": "Developer"},
            "personal": "p_ravi_new",
            "channels": {"team": "100", "developer": "200"},
            "keys": {"team": ["kt1"], "developer": ["kd1"]},
            "members": {"10": {"name": "Meera", "role": "Manager"}, "20": {"name": "Ravi", "role": "Developer"}},
            "cursors": {},
            "listed": True,
            "inbox": [],
            "outbox": [],
            "skipped": 0,
            "synced_at": 0,
            "seen": [],
        }
        old_key_ab1k = team.pack_keys("p_ravi_old", "100", "10", "20", {"team": "kt2"})
        invalid_opened_ab1k = team.pack_keys("p_ravi_new", "100", "10", "20", {"team": ""})
        bot1 = _FakeSyncBot(
            fetch_fn=lambda ch, after, dl: (
                [{"id": "1", "author": "10", "text": old_key_ab1k, "ts": 100}],
                True,
            )
            if ch == "100"
            else ([], True)
        )
        with acting_as(self.tmp), patch.object(discord_api, "Bot", return_value=bot1):
            team.sync(state)
        self.assertEqual(state["skipped"], 0)

        bot2 = _FakeSyncBot(
            fetch_fn=lambda ch, after, dl: (
                [{"id": "2", "author": "10", "text": invalid_opened_ab1k, "ts": 101}],
                True,
            )
            if ch == "100"
            else ([], True)
        )
        with acting_as(self.tmp), patch.object(discord_api, "Bot", return_value=bot2):
            team.sync(state)
        self.assertEqual(state["skipped"], 1)

    def test_sync_unit_role_channel_removed_author_still_arrives(self) -> None:
        state = {
            "v": 1,
            "team": "Acme",
            "guild": "1",
            "manager": "10",
            "token": "tok_asha",
            "me": {"id": "30", "name": "Asha", "role": "Developer"},
            "personal": "p_asha",
            "channels": {"team": "100", "developer": "200"},
            "keys": {"team": ["kt1"], "developer": ["kd1"]},
            "members": {
                "10": {"name": "Meera", "role": "Manager"},
                "20": {"name": "Ravi", "role": "Developer"},
                "30": {"name": "Asha", "role": "Developer"},
            },
            "cursors": {},
            "listed": True,
            "inbox": [],
            "outbox": [],
            "skipped": 0,
            "synced_at": 0,
            "seen": [],
        }
        ravi_role_msg = team.pack("kd1", "200", "20", {"k": "msg", "to": "developer", "text": "from ravi before removal"})
        new_list = team.pack(
            "kt1",
            "100",
            "10",
            {
                "k": "members",
                "team": "Acme",
                "members": {
                    "10": {"name": "Meera", "role": "Manager"},
                    "30": {"name": "Asha", "role": "Developer"},
                },
            },
        )
        ravi_team_after = team.pack("kt1", "100", "20", {"k": "msg", "to": "everyone", "text": "ignored in team"})
        bot = _FakeSyncBot(
            fetch_fn=lambda ch, after, dl: (
                [{"id": "50", "author": "20", "text": ravi_role_msg, "ts": 100}],
                True,
            )
            if ch == "200"
            else (
                [
                    {"id": "60", "author": "10", "text": new_list, "ts": 101},
                    {"id": "61", "author": "20", "text": ravi_team_after, "ts": 102},
                ],
                True,
            )
        )
        with acting_as(self.tmp), patch.object(discord_api, "Bot", return_value=bot):
            team.sync(state)
        self.assertEqual([m["text"] for m in state["inbox"]], ["from ravi before removal"])
        self.assertEqual(state["inbox"][0]["from"], "Ravi")
        self.assertEqual(state["inbox"][0]["role"], "Developer")
        self.assertNotIn("20", state["members"])

    def _removal_base_state(self) -> dict:
        return {
            "v": 1,
            "team": "Acme",
            "guild": "1",
            "manager": "10",
            "token": "tok_asha",
            "me": {"id": "30", "name": "Asha", "role": "Developer"},
            "personal": "p_asha",
            "channels": {"team": "100", "developer": "200"},
            "keys": {"team": ["kt1"], "developer": ["kd1"]},
            "members": {
                "10": {"name": "Meera", "role": "Manager"},
                "20": {"name": "Ravi", "role": "Developer"},
                "30": {"name": "Asha", "role": "Developer"},
            },
            "cursors": {},
            "listed": True,
            "inbox": [],
            "outbox": [],
            "skipped": 0,
            "synced_at": 0,
            "seen": [],
        }

    def test_process_messages_removed_role_before_and_after_list(self) -> None:
        list_without_ravi = team.pack(
            "kt1",
            "100",
            "10",
            {
                "k": "members",
                "team": "Acme",
                "members": {
                    "10": {"name": "Meera", "role": "Manager"},
                    "30": {"name": "Asha", "role": "Developer"},
                },
            },
        )
        ravi_before = team.pack("kd1", "200", "20", {"k": "msg", "to": "developer", "text": "before removal"})
        ravi_after = team.pack("kd1", "200", "20", {"k": "msg", "to": "developer", "text": "after removal"})

        # (a) role message id 50 arrives after list id 60 without Ravi
        state_a = self._removal_base_state()
        team._process_messages(state_a, "100", "team", [{"id": "60", "author": "10", "text": list_without_ravi, "ts": 100}])
        self.assertEqual(state_a["removed"], {"20": {"name": "Ravi", "role": "Developer", "before": "60"}})
        team._process_messages(state_a, "200", "developer", [{"id": "50", "author": "20", "text": ravi_before, "ts": 90}])
        self.assertEqual(len(state_a["inbox"]), 1)
        self.assertEqual(state_a["inbox"][0]["from"], "Ravi")
        self.assertEqual(state_a["inbox"][0]["role"], "Developer")
        self.assertEqual(state_a["inbox"][0]["text"], "before removal")
        self.assertEqual(state_a["skipped"], 0)

        # (b) role message id 62 is ignored, inbox empty, skipped unchanged
        state_b = self._removal_base_state()
        team._process_messages(state_b, "100", "team", [{"id": "60", "author": "10", "text": list_without_ravi, "ts": 100}])
        team._process_messages(state_b, "200", "developer", [{"id": "62", "author": "20", "text": ravi_after, "ts": 110}])
        self.assertEqual(state_b["inbox"], [])
        self.assertEqual(state_b["skipped"], 0)

    def test_process_messages_removed_survives_json_roundtrip(self) -> None:
        list_without_ravi = team.pack(
            "kt1",
            "100",
            "10",
            {
                "k": "members",
                "team": "Acme",
                "members": {
                    "10": {"name": "Meera", "role": "Manager"},
                    "30": {"name": "Asha", "role": "Developer"},
                },
            },
        )
        ravi_before = team.pack("kd1", "200", "20", {"k": "msg", "to": "developer", "text": "across syncs"})

        state = self._removal_base_state()
        team._process_messages(state, "100", "team", [{"id": "60", "author": "10", "text": list_without_ravi, "ts": 100}])
        reloaded = json.loads(json.dumps(state))
        team._process_messages(reloaded, "200", "developer", [{"id": "50", "author": "20", "text": ravi_before, "ts": 90}])
        self.assertEqual(len(reloaded["inbox"]), 1)
        self.assertEqual(reloaded["inbox"][0]["from"], "Ravi")
        self.assertEqual(reloaded["inbox"][0]["role"], "Developer")
        self.assertEqual(reloaded["inbox"][0]["text"], "across syncs")

    def test_process_messages_removed_ignored_in_team_channel(self) -> None:
        list_without_ravi = team.pack(
            "kt1",
            "100",
            "10",
            {
                "k": "members",
                "team": "Acme",
                "members": {
                    "10": {"name": "Meera", "role": "Manager"},
                    "30": {"name": "Asha", "role": "Developer"},
                },
            },
        )
        ravi_team_msg = team.pack("kt1", "100", "20", {"k": "msg", "to": "everyone", "text": "team msg"})

        state = self._removal_base_state()
        team._process_messages(state, "100", "team", [{"id": "60", "author": "10", "text": list_without_ravi, "ts": 100}])
        team._process_messages(state, "100", "team", [{"id": "50", "author": "20", "text": ravi_team_msg, "ts": 90}])
        self.assertEqual(state["inbox"], [])
        self.assertEqual(state["skipped"], 0)

    def test_process_messages_relisted_member_cleared_from_removed(self) -> None:
        list_without_ravi = team.pack(
            "kt1",
            "100",
            "10",
            {
                "k": "members",
                "team": "Acme",
                "members": {
                    "10": {"name": "Meera", "role": "Manager"},
                    "30": {"name": "Asha", "role": "Developer"},
                },
            },
        )
        list_with_ravi = team.pack(
            "kt1",
            "100",
            "10",
            {
                "k": "members",
                "team": "Acme",
                "members": {
                    "10": {"name": "Meera", "role": "Manager"},
                    "20": {"name": "Ravi", "role": "Developer"},
                    "30": {"name": "Asha", "role": "Developer"},
                },
            },
        )
        ravi_new = team.pack("kd1", "200", "20", {"k": "msg", "to": "developer", "text": "i am back"})

        state = self._removal_base_state()
        team._process_messages(state, "100", "team", [{"id": "60", "author": "10", "text": list_without_ravi, "ts": 100}])
        self.assertIn("20", state["removed"])
        team._process_messages(state, "100", "team", [{"id": "70", "author": "10", "text": list_with_ravi, "ts": 110}])
        self.assertNotIn("20", state["removed"])
        team._process_messages(state, "200", "developer", [{"id": "75", "author": "20", "text": ravi_new, "ts": 120}])
        self.assertEqual([m["text"] for m in state["inbox"]], ["i am back"])
        self.assertEqual(state["skipped"], 0)

    def test_process_messages_never_member_ignored(self) -> None:
        stranger_team = team.pack("kt1", "100", "99", {"k": "msg", "to": "everyone", "text": "stranger team"})
        stranger_role = team.pack("kd1", "200", "99", {"k": "msg", "to": "developer", "text": "stranger role"})

        state = self._removal_base_state()
        team._process_messages(state, "100", "team", [{"id": "50", "author": "99", "text": stranger_team, "ts": 90}])
        team._process_messages(state, "200", "developer", [{"id": "51", "author": "99", "text": stranger_role, "ts": 91}])
        self.assertEqual(state["inbox"], [])
        self.assertEqual(state["skipped"], 0)


class TestTeamFake(unittest.TestCase):
    """Integration tests for server/team.py against FakeDiscord."""

    def setUp(self) -> None:
        self.fake = FakeDiscord()
        self.fake.start()
        self.addCleanup(self.fake.stop)
        p = patch.object(discord_api, "API", self.fake.url)
        p.start()
        self.addCleanup(p.stop)

        self.homes = make_team(self.fake, ("Ravi", "Developer"), ("Asha", "Tester"))
        self.addCleanup(shutil.rmtree, self.homes["Meera"].parent, True)

    def _sync(self, name: str) -> dict:
        with acting_as(self.homes[name]):
            with team.team_lock():
                st = team.load()
                assert st is not None
                team.sync(st)
                return st

    def _send(self, sender: str, channel_name: str, to: str, text: str) -> str:
        with acting_as(self.homes[sender]):
            st = team.load()
            assert st is not None
            ch = st["channels"][channel_name]
            sealed = team.pack(st["keys"][channel_name][0], ch, st["me"]["id"], {"k": "msg", "to": to, "text": text})
            st["outbox"].append([ch, sealed])
            team.save(st)
            team.sync(st)
            return sealed

    def test_offline_member_gets_everything(self) -> None:
        with acting_as(self.homes["Ravi"]):
            ravi = team.load()
            assert ravi is not None
            ch = ravi["channels"]["team"]
            key = ravi["keys"]["team"][0]
            ravi_id = ravi["me"]["id"]
            for i in range(120):
                ravi["outbox"].append([ch, team.pack(key, ch, ravi_id, {"k": "msg", "to": "everyone", "text": f"m-{i}"})])
            team.save(ravi)
            team.sync(ravi)

        asha = self._sync("Asha")
        self.assertEqual([m["text"] for m in asha["inbox"]], [f"m-{i}" for i in range(120)])

        asha2 = self._sync("Asha")
        self.assertEqual(len(asha2["inbox"]), 120)

    def test_stranger_is_ignored(self) -> None:
        with acting_as(self.homes["Ravi"]):
            ravi = team.load()
            assert ravi is not None
            team_ch = ravi["channels"]["team"]
            team_key = ravi["keys"]["team"][0]

        stranger_tok = self.fake.add_bot("Stranger", discord_api.MEMBER_PERMS)
        stranger = discord_api.Bot(stranger_tok)
        stranger_id = stranger.me()["id"]
        with acting_as(self.homes["Meera"]):
            meera = team.load()
            assert meera is not None
            discord_api.Bot(meera["token"]).allow(team_ch, stranger_id)

        stranger.post(team_ch, team.pack(team_key, team_ch, stranger_id, {"k": "msg", "to": "everyone", "text": "boo"}))
        asha = self._sync("Asha")
        self.assertEqual(asha["inbox"], [])
        self.assertEqual(asha["skipped"], 0)

    def test_member_cannot_publish_a_member_list_or_keys(self) -> None:
        with acting_as(self.homes["Ravi"]):
            ravi = team.load()
            assert ravi is not None
            team_ch = ravi["channels"]["team"]
            team_key = ravi["keys"]["team"][0]
            ravi_id = ravi["me"]["id"]

        with acting_as(self.homes["Asha"]):
            asha_before = team.load()
            assert asha_before is not None
            asha_id = asha_before["me"]["id"]
            asha_personal = asha_before["personal"]
            before_members = dict(asha_before["members"])
            before_keys = json.loads(json.dumps(asha_before["keys"]))

        rogue_list = team.pack(team_key, team_ch, ravi_id, {"k": "members", "team": "Acme", "members": {ravi_id: {"name": "Ravi", "role": "Developer"}}})
        rogue_keys = team.pack_keys(asha_personal, team_ch, ravi_id, asha_id, {"team": "rogue_key"})
        with acting_as(self.homes["Ravi"]):
            ravi["outbox"].extend([[team_ch, rogue_list], [team_ch, rogue_keys]])
            team.save(ravi)
            team.sync(ravi)

        asha_after = self._sync("Asha")
        self.assertEqual(asha_after["members"], before_members)
        self.assertEqual(asha_after["keys"], before_keys)

    def test_new_member_does_not_get_older_messages(self) -> None:
        with acting_as(self.homes["Asha"]):
            asha = team.load()
            assert asha is not None
            asha["listed"] = False
            asha_id = asha["me"]["id"]
            team.save(asha)

        self._send("Ravi", "team", "everyone", "before-list")
        with acting_as(self.homes["Meera"]):
            meera = team.load()
            assert meera is not None
            team_ch = meera["channels"]["team"]
            meera["outbox"].append([team_ch, team.pack(meera["keys"]["team"][0], team_ch, meera["me"]["id"], team.member_list(meera))])
            team.save(meera)
            team.sync(meera)
        self._send("Ravi", "team", asha_id, "after-list")

        asha_after = self._sync("Asha")
        self.assertTrue(asha_after["listed"])
        self.assertEqual([m["text"] for m in asha_after["inbox"]], ["after-list"])

    def test_role_message_with_a_brand_new_key_is_not_lost(self) -> None:
        with acting_as(self.homes["Meera"]):
            meera = team.load()
            assert meera is not None
            team_ch = meera["channels"]["team"]
            dev_ch = meera["channels"]["developer"]
            mgr_id = meera["me"]["id"]
            mgr_bot = discord_api.Bot(meera["token"])
            team_key = meera["keys"]["team"][0]

        with acting_as(self.homes["Ravi"]):
            ravi = team.load()
            assert ravi is not None
            ravi_id = ravi["me"]["id"]
            ravi_personal = ravi["personal"]

        new_dev_key = team.new_key()

        def inject_between_fetches() -> None:
            mgr_bot.post(team_ch, team.pack_keys(ravi_personal, team_ch, mgr_id, ravi_id, {"developer": new_dev_key}))
            mgr_bot.post(dev_ch, team.pack(new_dev_key, dev_ch, mgr_id, {"k": "msg", "to": "developer", "text": "secret-new-key"}))

        self.fake.before_get(f"/channels/{team_ch}/messages", inject_between_fetches, count=1)

        self._sync("Ravi")
        ravi_after = self._sync("Ravi")
        self.assertEqual([m["text"] for m in ravi_after["inbox"]], ["secret-new-key"])
        self.assertEqual(ravi_after["skipped"], 0)
        self.assertEqual(ravi_after["keys"]["developer"][0], new_dev_key)

        # Also verify key message + role message both arriving in a single sync
        new_dev_key_2 = team.new_key()
        mgr_bot.post(team_ch, team.pack_keys(ravi_personal, team_ch, mgr_id, ravi_id, {"developer": new_dev_key_2}))
        mgr_bot.post(dev_ch, team.pack(new_dev_key_2, dev_ch, mgr_id, {"k": "msg", "to": "developer", "text": "same-sync-key"}))
        ravi_after_2 = self._sync("Ravi")
        self.assertEqual([m["text"] for m in ravi_after_2["inbox"]], ["secret-new-key", "same-sync-key"])
        self.assertEqual(ravi_after_2["skipped"], 0)

    def test_broken_content_does_not_block_later_messages(self) -> None:
        with acting_as(self.homes["Ravi"]):
            ravi = team.load()
            assert ravi is not None
            team_ch = ravi["channels"]["team"]
            key = ravi["keys"]["team"][0]
            ravi_id = ravi["me"]["id"]
            tag = f"t1:{team_ch}:{ravi_id}"
            bad1 = "ab1.e1.not_valid_base64"
            bad2 = "ab1." + wire.seal(key, tag, "[1,2,3]")
            bad3 = team.pack(key, team_ch, ravi_id, {"k": "msg", "to": "everyone", "text": 42})
            bad4 = team.pack(key, team_ch, ravi_id, {"k": "msg", "text": "missing to"})
            good = team.pack(key, team_ch, ravi_id, {"k": "msg", "to": "everyone", "text": "all good"})
            for item in (bad1, bad2, bad3, bad4, good):
                ravi["outbox"].append([team_ch, item])
            team.save(ravi)
            team.sync(ravi)

        asha = self._sync("Asha")
        self.assertEqual([m["text"] for m in asha["inbox"]], ["all good"])
        self.assertEqual(asha["skipped"], 4)

    def test_plain_chat_in_the_channel_is_ignored(self) -> None:
        with acting_as(self.homes["Ravi"]):
            ravi = team.load()
            assert ravi is not None
            team_ch = ravi["channels"]["team"]
        self.fake.post_as_user(team_ch, "hello humans")
        asha = self._sync("Asha")
        self.assertEqual(asha["inbox"], [])
        self.assertEqual(asha["skipped"], 0)

    def test_old_messages_open_after_a_key_change(self) -> None:
        self._send("Meera", "team", "everyone", "old-key-msg")
        new_team_key = team.new_key()
        with acting_as(self.homes["Asha"]):
            asha = team.load()
            assert asha is not None
            asha["keys"]["team"].insert(0, new_team_key)
            team.save(asha)
        asha_after = self._sync("Asha")
        self.assertEqual([m["text"] for m in asha_after["inbox"]], ["old-key-msg"])

    def test_two_sessions_do_not_repeat_or_lose(self) -> None:
        for i in range(10):
            self._send("Ravi", "team", "everyone", f"msg-{i}")

        with acting_as(self.homes["Asha"]):
            asha = team.load()
            assert asha is not None
            team_ch = asha["channels"]["team"]
        self.fake.delay_next("GET", f"/channels/{team_ch}/messages", 0.15, count=1)

        script = "\n".join(
            [
                "from unittest.mock import patch",
                "import server.discord_api as d",
                "import server.team as t",
                f"p = patch.object(d, 'API', {self.fake.url!r})",
                "p.start()",
                "print(t.t_team_inbox())",
            ]
        )
        env = dict(os.environ, BRIDGE_HOME=str(self.homes["Asha"]))
        repo_root = str(Path(__file__).resolve().parent.parent)
        t0 = time.monotonic()
        p1 = subprocess.Popen(
            [sys.executable, "-c", script],
            env=env,
            cwd=repo_root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        p2 = subprocess.Popen(
            [sys.executable, "-c", script],
            env=env,
            cwd=repo_root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        out1, err1 = p1.communicate(timeout=5)
        out2, err2 = p2.communicate(timeout=5)
        elapsed = time.monotonic() - t0
        self.assertEqual(p1.returncode, 0, err1)
        self.assertEqual(p2.returncode, 0, err2)
        self.assertLess(elapsed, 3.0)

        combined = out1 + "\n" + out2
        found = re.findall(r"\bmsg-\d+\b", combined)
        self.assertEqual(sorted(found), [f"msg-{i}" for i in range(10)])
        with acting_as(self.homes["Asha"]):
            asha_final = team.load()
            assert asha_final is not None
            self.assertEqual(asha_final["inbox"], [])

    def test_failed_post_stays_in_outbox(self) -> None:
        with acting_as(self.homes["Ravi"]):
            ravi = team.load()
            assert ravi is not None
            team_ch = ravi["channels"]["team"]
            sealed = team.pack(ravi["keys"]["team"][0], team_ch, ravi["me"]["id"], {"k": "msg", "to": "everyone", "text": "retry-me"})
            ravi["outbox"].append([team_ch, sealed])
            team.save(ravi)

            self.fake.fail_next("POST", f"/channels/{team_ch}/messages", 500, count=1)
            with self.assertRaises(DiscordError):
                team.sync(ravi)
            ravi_after_fail = team.load()
            assert ravi_after_fail is not None
            self.assertEqual(ravi_after_fail["outbox"], [[team_ch, sealed]])

            team.sync(ravi_after_fail)
            ravi_after_ok = team.load()
            assert ravi_after_ok is not None
            self.assertEqual(ravi_after_ok["outbox"], [])

        asha = self._sync("Asha")
        self.assertEqual([m["text"] for m in asha["inbox"]], ["retry-me"])

    def test_access_lost(self) -> None:
        # Kick Ravi
        with acting_as(self.homes["Ravi"]):
            ravi = team.load()
            assert ravi is not None
            ravi_path = team.team_path()
            self.fake.kick(ravi["guild"], ravi["token"])
            with self.assertRaises(team.AccessLost) as ctx1:
                team.sync(ravi)
            self.assertIn("Acme", str(ctx1.exception))
            self.assertTrue(ravi_path.exists())

        # Token reset for Asha
        with acting_as(self.homes["Asha"]):
            asha = team.load()
            assert asha is not None
            asha_path = team.team_path()
            self.fake.reset_token(asha["token"])
            with self.assertRaises(team.AccessLost) as ctx2:
                team.sync(asha)
            self.assertIn("Acme", str(ctx2.exception))
            self.assertTrue(asha_path.exists())

    def test_state_file_is_private(self) -> None:
        if os.name == "nt":
            self.skipTest("POSIX permissions not used on Windows")
        with acting_as(self.homes["Ravi"]):
            mode = team.team_path().stat().st_mode & 0o777
            self.assertEqual(mode, 0o600)

    def test_repeated_post_is_shown_once(self) -> None:
        with acting_as(self.homes["Ravi"]):
            ravi = team.load()
            assert ravi is not None
            team_ch = ravi["channels"]["team"]
            sealed = team.pack(ravi["keys"]["team"][0], team_ch, ravi["me"]["id"], {"k": "msg", "to": "everyone", "text": "echo"})
            bot = discord_api.Bot(ravi["token"])
            bot.post(team_ch, sealed)
            bot.post(team_ch, sealed)

        asha = self._sync("Asha")
        self.assertEqual([m["text"] for m in asha["inbox"]], ["echo"])
        self.assertEqual(asha["skipped"], 0)

    def test_role_channel_failure_still_delivers_team_messages(self) -> None:
        self._send("Meera", "team", "everyone", "important")
        with acting_as(self.homes["Ravi"]):
            ravi = team.load()
            assert ravi is not None
            dev_ch = ravi["channels"]["developer"]
            self.fake.fail_next("GET", f"/channels/{dev_ch}/messages", 500, count=1)
            with self.assertRaises(DiscordError):
                team.sync(ravi)
            saved = team.load()
            assert saved is not None
            self.assertEqual([m["text"] for m in saved["inbox"]], ["important"])


if __name__ == "__main__":
    unittest.main()
