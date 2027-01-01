"""Tests for server/team_cli.py."""
from __future__ import annotations

import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import unicodedata
import unittest
from unittest.mock import patch
import urllib.error
import urllib.parse

import server.discord_api as discord_api
from server.discord_api import MANAGER_PERMS, MEMBER_PERMS, DiscordError
import server.team as team
import server.team_cli as team_cli
from tests.fake_discord import FakeDiscord
from tests.team_helpers import acting_as


class _InMemoryHTTPResponse:
    def __init__(self, body: bytes, status: int = 200, headers: dict[str, str] | None = None):
        self._buf = io.BytesIO(body)
        self.status = status
        self.headers = headers or {}

    def read(self, n: int = -1) -> bytes:
        return self._buf.read(n)

    def close(self) -> None:
        return None


def _make_inmemory_urlopen(fake: FakeDiscord):
    """Route relay_urlopen directly to an unstarted FakeDiscord without sockets."""

    def _urlopen(req, timeout=10.0, backoffs=(), sleep_fn=time.sleep):
        parsed = urllib.parse.urlsplit(req.full_url)
        raw_path = parsed.path
        if raw_path == "/api/v10":
            norm_path = "/"
        elif raw_path.startswith("/api/v10/"):
            norm_path = raw_path[8:]
        else:
            norm_path = raw_path or "/"
        query = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        method = req.get_method().upper()
        headers = {k: v for k, v in req.header_items()}
        raw_body = req.data or b""

        fake._record_request(method, norm_path, headers, raw_body)
        if method == "GET":
            cb = fake._pop_before_get(norm_path)
            if cb is not None:
                cb()

        delay = fake._pop_delay(method, norm_path)
        if delay > 0:
            t = timeout() if callable(timeout) else timeout
            if t is not None and delay > t:
                raise TimeoutError("timed out")
            time.sleep(delay)

        fail_spec = fake._pop_fail(method, norm_path)
        if fail_spec is not None:
            status, body = fail_spec
            payload = json.dumps(body if body is not None else {"message": f"Injected {status}"}).encode("utf-8")
            raise urllib.error.HTTPError(req.full_url, status, f"HTTP {status}", {}, io.BytesIO(payload))

        drop_after = fake._pop_drop(method, norm_path)
        if drop_after is False:
            raise ConnectionResetError("dropped before handling")

        status, resp_body, is_bytes = fake._dispatch(method, norm_path, query, headers, raw_body)
        if drop_after is True:
            raise ConnectionResetError("dropped after handling")

        if status >= 400:
            payload = resp_body if is_bytes else json.dumps(resp_body).encode("utf-8")
            raise urllib.error.HTTPError(req.full_url, status, f"HTTP {status}", {}, io.BytesIO(payload))

        if is_bytes:
            return _InMemoryHTTPResponse(resp_body, status=status)
        if resp_body is None:
            return _InMemoryHTTPResponse(b"", status=status)
        return _InMemoryHTTPResponse(json.dumps(resp_body).encode("utf-8"), status=status)

    return _urlopen


def _run_cli(argv: list[str], answers: list[str] | None = None, hidden: list[str] | None = None) -> tuple[int, list[str]]:
    lines: list[str] = []
    ans_it = iter(answers or [])
    hid_it = iter(hidden or [])

    def ask(prompt: str = "") -> str:
        if prompt:
            lines.append(prompt)
        return next(ans_it)

    def ask_hidden(prompt: str = "") -> str:
        if prompt:
            lines.append(prompt)
        return next(hid_it)

    rc = team_cli.main(argv, ask=ask, ask_hidden=ask_hidden, out=lines.append)
    return rc, lines


def _extract_code(lines: list[str]) -> str:
    for line in lines:
        s = line.strip()
        if s.startswith("brt1."):
            return s
    raise AssertionError(f"No invite code found in output: {lines!r}")


class _TeamCliTestsMixin:
    fake: FakeDiscord

    def _new_home(self, label: str = "home") -> Path:
        p = Path(tempfile.mkdtemp(prefix=f"ab_cli_{label}_"))
        self.addCleanup(shutil.rmtree, p, True)
        return p

    def _create_team(self, mgr_home: Path, team_name: str = "Acme", mgr_name: str = "Meera") -> tuple[str, list[str]]:
        mgr_tok = self.fake.add_bot(mgr_name, perms=MANAGER_PERMS)
        with acting_as(mgr_home):
            rc, lines = _run_cli(["create"], answers=[team_name, mgr_name], hidden=[mgr_tok])
        self.assertEqual(rc, 0, "\n".join(lines))
        return mgr_tok, lines

    def _invite_member(
        self,
        mgr_home: Path,
        name: str,
        role: str,
        mem_tok: str,
        confirm_new_role: bool = False,
    ) -> tuple[str, list[str]]:
        answers = [name, role]
        if confirm_new_role:
            answers.append("yes")
        with acting_as(mgr_home):
            rc, lines = _run_cli(["invite"], answers=answers, hidden=[mem_tok])
        self.assertEqual(rc, 0, "\n".join(lines))
        return _extract_code(lines), lines

    def _join_with_code(self, mem_home: Path, code: str) -> dict:
        d = team.parse_code(code)
        state = {
            "v": 1,
            "team": d["T"],
            "guild": d["g"],
            "manager": d["m"],
            "token": d["t"],
            "me": {"id": d["b"], "name": d["n"], "role": d["r"]},
            "personal": d["p"],
            "channels": dict(d["c"]),
            "keys": {k: list(v) for k, v in d["k"].items()},
            "members": {},
            "cursors": {},
            "listed": False,
            "inbox": [],
            "outbox": [],
            "skipped": 0,
            "synced_at": 0,
            "seen": [],
        }
        with acting_as(mem_home):
            team.save(state)
            with team.team_lock():
                st = team.load()
                assert st is not None
                team.sync(st)
                return st

    def test_create_reports_every_problem_at_once(self) -> None:
        home = self._new_home("bad_create")
        bad_tok = self.fake.add_bot("Meera", perms=MEMBER_PERMS, intent=False)
        with acting_as(home):
            rc, lines = _run_cli(["create"], answers=["Acme", "Meera"], hidden=[bad_tok])
        self.assertEqual(rc, 1)
        joined = "\n".join(lines)
        self.assertIn("Message Content", joined)
        self.assertIn("Manage Roles", joined)
        self.assertIn("Manage Channels", joined)
        self.assertIn("Kick Members", joined)
        self.assertEqual(self.fake._channels, {})
        with acting_as(home):
            self.assertIsNone(team.load())

        # Also check not in any server + intent off
        home2 = self._new_home("no_guild")
        orphan_tok = self.fake.add_bot("Orphan", perms=MANAGER_PERMS, intent=False, in_guild=False)
        with acting_as(home2):
            rc2, lines2 = _run_cli(["create"], answers=["Acme", "Meera"], hidden=[orphan_tok])
        self.assertEqual(rc2, 1)
        joined2 = "\n".join(lines2)
        self.assertIn("Message Content", joined2)
        self.assertIn("server", joined2.lower())

    def test_create_makes_a_private_team_channel(self) -> None:
        home = self._new_home("mgr")
        mgr_tok, lines = self._create_team(home)
        mgr_id = self.fake.bot_id(mgr_tok)

        with acting_as(home):
            st = team.load()
            assert st is not None
            self.assertEqual(st["v"], 1)
            self.assertEqual(st["team"], "Acme")
            self.assertEqual(st["guild"], self.fake.default_guild)
            self.assertEqual(st["manager"], mgr_id)
            self.assertEqual(st["token"], mgr_tok)
            self.assertEqual(st["me"], {"id": mgr_id, "name": "Meera", "role": "Manager"})
            self.assertIsNone(st["personal"])
            self.assertTrue(st["listed"])
            self.assertEqual(st["seen"], [])
            self.assertEqual(list(st["channels"].keys()), ["team"])
            self.assertEqual(list(st["keys"].keys()), ["team"])
            self.assertEqual(len(st["keys"]["team"]), 1)
            self.assertEqual(st["members"], {mgr_id: {"name": "Meera", "role": "Manager"}})
            self.assertEqual(st["outbox"], [])

            team_ch = st["channels"]["team"]
            ch_obj = self.fake._channels[team_ch]
            self.assertEqual(ch_obj["name"], "ab-team")
            by_id = {o["id"]: o for o in ch_obj["overwrites"]}
            self.assertEqual(by_id[self.fake.default_guild]["deny"], str(1 << 10))
            self.assertEqual(by_id[mgr_id]["allow"], str(MEMBER_PERMS))

        joined = "\n".join(lines)
        self.assertIn(f'python3 "{Path(team_cli.__file__).resolve()}" invite', joined)

    def test_create_refuses_a_second_team(self) -> None:
        home1 = self._new_home("mgr1")
        self._create_team(home1)

        # Second team on same laptop
        other_guild = self.fake.add_guild("Other Guild")
        tok2 = self.fake.add_bot("Meera2", perms=MANAGER_PERMS, guild=other_guild)
        with acting_as(home1):
            rc, lines = _run_cli(["create"], answers=["Beta", "Meera2"], hidden=[tok2])
            self.assertEqual(rc, 1)
            st = team.load()
            assert st is not None
            self.assertEqual(st["team"], "Acme")

        # Second team in the same server (case-insensitive ab-team check)
        home2 = self._new_home("mgr2")
        tok3 = self.fake.add_bot("OtherMgr", perms=MANAGER_PERMS, guild=self.fake.default_guild)
        with acting_as(home2):
            rc2, lines2 = _run_cli(["create"], answers=["Beta", "OtherMgr"], hidden=[tok3])
            self.assertEqual(rc2, 1)
            joined2 = "\n".join(lines2).lower()
            self.assertIn("ab-team", joined2)
            self.assertIn("old team", joined2)
            self.assertIn("delete the ab- channels in discord first", joined2)
            self.assertIsNone(team.load())

        # Case-insensitive check when channel is AB-Team
        ch_id = next(iter(self.fake._channels))
        self.fake._channels[ch_id]["name"] = "AB-Team"
        with acting_as(home2):
            rc3, lines3 = _run_cli(["create"], answers=["Beta", "OtherMgr"], hidden=[tok3])
            self.assertEqual(rc3, 1)
            self.assertIn("delete the ab- channels in discord first", "\n".join(lines3).lower())
            self.assertIsNone(team.load())

    def test_invite_waits_until_the_bot_is_added(self) -> None:
        mgr_home = self._new_home("mgr")
        self._create_team(mgr_home)
        ravi_tok = self.fake.add_bot("RaviBot", perms=MEMBER_PERMS, in_guild=False)
        ravi_id = self.fake.bot_id(ravi_tok)

        lines: list[str] = []
        prompts_iter = iter(["Ravi", "Developer", "yes"])

        def ask(prompt: str = "") -> str:
            if prompt:
                lines.append(prompt)
            if "Enter" in prompt or "added" in prompt.lower():
                self.fake._guilds[self.fake.default_guild]["members"][ravi_id] = MEMBER_PERMS
                return ""
            return next(prompts_iter)

        with acting_as(mgr_home):
            rc = team_cli.main(["invite"], ask=ask, ask_hidden=lambda p="": ravi_tok, out=lines.append)
        self.assertEqual(rc, 0, "\n".join(lines))
        joined = "\n".join(lines)
        self.assertIn("https://discord.com/oauth2/authorize?", joined)
        self.assertIn(f"client_id={ravi_id}", joined)
        _extract_code(lines)

    def test_invite_code_works(self) -> None:
        mgr_home = self._new_home("mgr")
        ravi_home = self._new_home("ravi")
        asha_home = self._new_home("asha")
        self._create_team(mgr_home)

        ravi_tok = self.fake.add_bot("RaviBot", perms=MEMBER_PERMS)
        ravi_code, ravi_lines = self._invite_member(mgr_home, "Ravi", "Developer", ravi_tok, confirm_new_role=True)
        self.assertTrue(
            any("Send this privately. Anyone with this code can join as Ravi. Delete the message after they join." in ln for ln in ravi_lines)
        )
        self.assertIn(ravi_code, [ln.strip() for ln in ravi_lines])

        asha_tok = self.fake.add_bot("AshaBot", perms=MEMBER_PERMS)
        asha_code, _ = self._invite_member(mgr_home, "Asha", "Tester", asha_tok, confirm_new_role=True)

        asha_parsed = team.parse_code(asha_code)
        self.assertEqual(set(asha_parsed["c"].keys()), {"team", "tester"})
        self.assertEqual(set(asha_parsed["k"].keys()), {"team", "tester"})

        ravi_state = self._join_with_code(ravi_home, ravi_code)
        asha_state = self._join_with_code(asha_home, asha_code)
        self.assertTrue(ravi_state["listed"])
        self.assertTrue(asha_state["listed"])

        # Send a message from Ravi to Asha on team channel
        with acting_as(ravi_home):
            st = team.load()
            assert st is not None
            tch = st["channels"]["team"]
            st["outbox"].append([tch, team.pack(st["keys"]["team"][0], tch, st["me"]["id"], {"k": "msg", "to": asha_state["me"]["id"], "text": "hello asha"})])
            team.save(st)
            team.sync(st)

        with acting_as(asha_home):
            st = team.load()
            assert st is not None
            team.sync(st)
            self.assertEqual([m["text"] for m in st["inbox"]], ["hello asha"])

    def test_invite_same_person_again_reissues(self) -> None:
        mgr_home = self._new_home("mgr")
        self._create_team(mgr_home)
        ravi_tok1 = self.fake.add_bot("RaviBot", perms=MEMBER_PERMS)
        ravi_id = self.fake.bot_id(ravi_tok1)
        code1, _ = self._invite_member(mgr_home, "Ravi", "Developer", ravi_tok1, confirm_new_role=True)
        p1 = team.parse_code(code1)

        ravi_tok2 = self.fake.reset_token(ravi_tok1)
        code2, _ = self._invite_member(mgr_home, "ravi", "developer", ravi_tok2, confirm_new_role=False)
        p2 = team.parse_code(code2)

        self.assertEqual(p1["p"], p2["p"])
        self.assertEqual(p2["t"], ravi_tok2)
        with acting_as(mgr_home):
            st = team.load()
            assert st is not None
            self.assertEqual(len(st["members"]), 2)
            self.assertEqual(st["members"][ravi_id]["name"], "Ravi")

    def test_invite_rejects_clashing_names(self) -> None:
        mgr_home = self._new_home("mgr")
        mgr_tok, _ = self._create_team(mgr_home)
        ravi_tok = self.fake.add_bot("RaviBot", perms=MEMBER_PERMS)
        self._invite_member(mgr_home, "Ravi", "Developer", ravi_tok, confirm_new_role=True)

        other_tok = self.fake.add_bot("OtherBot", perms=MEMBER_PERMS)

        cases = [
            (["ravi", "Developer"], [other_tok]),          # same slug as Ravi with different bot
            (["Developer", "Tester", "yes"], [other_tok]), # name equal to existing role
            (["everyone", "Tester", "yes"], [other_tok]),  # reserved name
            (["manager", "Tester", "yes"], [other_tok]),   # reserved name
            (["team", "Tester", "yes"], [other_tok]),      # reserved name
            (["Asha", "Developer"], [ravi_tok]),           # bot already used by Ravi
            (["Asha", "Developer"], [mgr_tok]),            # manager's own bot
        ]
        for answers, hidden in cases:
            with acting_as(mgr_home):
                rc, lines = _run_cli(["invite"], answers=answers, hidden=hidden)
                self.assertEqual(rc, 1, f"Expected failure for {answers}: {lines}")
                st = team.load()
                assert st is not None
                self.assertEqual(len(st["members"]), 2)

    def test_new_role_needs_a_yes(self) -> None:
        mgr_home = self._new_home("mgr")
        self._create_team(mgr_home)
        ravi_tok = self.fake.add_bot("RaviBot", perms=MEMBER_PERMS)
        self._invite_member(mgr_home, "Ravi", "Developer", ravi_tok, confirm_new_role=True)

        ch_count_before = len(self.fake._channels)
        asha_tok = self.fake.add_bot("AshaBot", perms=MEMBER_PERMS)
        with acting_as(mgr_home):
            rc, lines = _run_cli(["invite"], answers=["Asha", "Developers", "no"], hidden=[asha_tok])
        self.assertEqual(rc, 1)
        self.assertIn("Developer", "\n".join(lines))
        self.assertEqual(len(self.fake._channels), ch_count_before)
        with acting_as(mgr_home):
            st = team.load()
            assert st is not None
            self.assertEqual(len(st["members"]), 2)
            self.assertNotIn("developers", st["channels"])

    def test_reserved_roles(self) -> None:
        mgr_home = self._new_home("mgr")
        self._create_team(mgr_home)
        asha_tok = self.fake.add_bot("AshaBot", perms=MEMBER_PERMS)
        for bad_role in ("team", "everyone", "manager", "Team", "EVERYONE", "Manager"):
            with acting_as(mgr_home):
                rc, lines = _run_cli(["invite"], answers=["Asha", bad_role], hidden=[asha_tok])
            self.assertEqual(rc, 1, f"Should refuse role {bad_role}")
        with acting_as(mgr_home):
            st = team.load()
            assert st is not None
            self.assertEqual(len(st["members"]), 1)

    def test_tester_cannot_open_the_developer_channel(self) -> None:
        mgr_home = self._new_home("mgr")
        self._create_team(mgr_home)
        ravi_tok = self.fake.add_bot("RaviBot", perms=MEMBER_PERMS)
        self._invite_member(mgr_home, "Ravi", "Developer", ravi_tok, confirm_new_role=True)
        asha_tok = self.fake.add_bot("AshaBot", perms=MEMBER_PERMS)
        self._invite_member(mgr_home, "Asha", "Tester", asha_tok, confirm_new_role=True)

        with acting_as(mgr_home):
            st = team.load()
            assert st is not None
            dev_ch = st["channels"]["developer"]

        asha_bot = discord_api.Bot(asha_tok)
        with self.assertRaises(DiscordError) as ctx:
            asha_bot.fetch_after(dev_ch, "0", time.monotonic() + 5.0)
        self.assertEqual(ctx.exception.status, 403)

    def test_remove_changes_keys_for_everyone_left(self) -> None:
        mgr_home = self._new_home("mgr")
        ravi_home = self._new_home("ravi")
        dev2_home = self._new_home("dev2")
        asha_home = self._new_home("asha")

        self._create_team(mgr_home)
        ravi_tok = self.fake.add_bot("RaviBot", perms=MEMBER_PERMS)
        ravi_code, _ = self._invite_member(mgr_home, "Ravi", "Developer", ravi_tok, confirm_new_role=True)
        dev2_tok = self.fake.add_bot("Dev2Bot", perms=MEMBER_PERMS)
        dev2_code, _ = self._invite_member(mgr_home, "DevTwo", "Developer", dev2_tok, confirm_new_role=False)
        asha_tok = self.fake.add_bot("AshaBot", perms=MEMBER_PERMS)
        asha_code, _ = self._invite_member(mgr_home, "Asha", "Tester", asha_tok, confirm_new_role=True)

        self._join_with_code(ravi_home, ravi_code)
        self._join_with_code(dev2_home, dev2_code)
        self._join_with_code(asha_home, asha_code)

        # Post an old message before removal that remaining members haven't synced yet
        with acting_as(mgr_home):
            st = team.load()
            assert st is not None
            tch = st["channels"]["team"]
            old_team_key = st["keys"]["team"][0]
            old_dev_key = st["keys"]["developer"][0]
            st["outbox"].append([tch, team.pack(old_team_key, tch, st["me"]["id"], {"k": "msg", "to": "everyone", "text": "before-remove"})])
            team.save(st)
            team.sync(st)

        # Remove Ravi
        with acting_as(mgr_home):
            rc, lines = _run_cli(["remove"], answers=["Ravi", "Ravi"])
        self.assertEqual(rc, 0, "\n".join(lines))

        with acting_as(mgr_home):
            mgr_st = team.load()
            assert mgr_st is not None
            new_team_key = mgr_st["keys"]["team"][0]
            new_dev_key = mgr_st["keys"]["developer"][0]
            self.assertNotEqual(new_team_key, old_team_key)
            self.assertNotEqual(new_dev_key, old_dev_key)

        # DevTwo gets new team and developer keys and old message
        with acting_as(dev2_home):
            d2 = team.load()
            assert d2 is not None
            team.sync(d2)
            self.assertEqual(d2["keys"]["team"][0], new_team_key)
            self.assertEqual(d2["keys"]["developer"][0], new_dev_key)
            self.assertEqual([m["text"] for m in d2["inbox"]], ["before-remove"])

        # Asha gets new team key and old message, and does NOT get developer key
        with acting_as(asha_home):
            ash = team.load()
            assert ash is not None
            team.sync(ash)
            self.assertEqual(ash["keys"]["team"][0], new_team_key)
            self.assertNotIn("developer", ash["keys"])
            self.assertEqual([m["text"] for m in ash["inbox"]], ["before-remove"])

        # DevTwo and Asha can message each other with new key
        with acting_as(dev2_home):
            d2 = team.load()
            assert d2 is not None
            d2["outbox"].append([d2["channels"]["team"], team.pack(d2["keys"]["team"][0], d2["channels"]["team"], d2["me"]["id"], {"k": "msg", "to": "everyone", "text": "after-remove"})])
            team.save(d2)
            team.sync(d2)
        with acting_as(asha_home):
            ash = team.load()
            assert ash is not None
            team.sync(ash)
            self.assertEqual([m["text"] for m in ash["inbox"]], ["before-remove", "after-remove"])

        # Ravi gets AccessLost
        with acting_as(ravi_home):
            rv = team.load()
            assert rv is not None
            with self.assertRaises(team.AccessLost):
                team.sync(rv)

    def test_remove_finishes_after_a_lost_connection(self) -> None:
        mgr_home = self._new_home("mgr")
        ravi_home = self._new_home("ravi")
        dev2_home = self._new_home("dev2")
        asha_home = self._new_home("asha")

        self._create_team(mgr_home)
        ravi_tok = self.fake.add_bot("RaviBot", perms=MEMBER_PERMS)
        ravi_code, _ = self._invite_member(mgr_home, "Ravi", "Developer", ravi_tok, confirm_new_role=True)
        dev2_tok = self.fake.add_bot("Dev2Bot", perms=MEMBER_PERMS)
        dev2_code, _ = self._invite_member(mgr_home, "DevTwo", "Developer", dev2_tok, confirm_new_role=False)
        asha_tok = self.fake.add_bot("AshaBot", perms=MEMBER_PERMS)
        asha_code, _ = self._invite_member(mgr_home, "Asha", "Tester", asha_tok, confirm_new_role=True)

        self._join_with_code(ravi_home, ravi_code)
        self._join_with_code(dev2_home, dev2_code)
        self._join_with_code(asha_home, asha_code)

        with acting_as(mgr_home):
            st = team.load()
            assert st is not None
            tch = st["channels"]["team"]

        # Fail on 2nd POST during remove's sync (1st key message succeeds, 2nd fails)
        orig_dispatch = self.fake._dispatch
        post_count = [0]

        def fail_second_post(method, path, query, headers, raw_body):
            if method == "POST" and path == f"/channels/{tch}/messages":
                post_count[0] += 1
                if post_count[0] == 2:
                    return 500, {"message": "lost connection"}, False
            return orig_dispatch(method, path, query, headers, raw_body)

        with patch.object(self.fake, "_dispatch", side_effect=fail_second_post):
            with acting_as(mgr_home):
                rc, lines = _run_cli(["remove"], answers=["Ravi", "Ravi"])
        self.assertEqual(rc, 0, "\n".join(lines))
        self.assertIn("next time the manager's Claude Code is open", "\n".join(lines))

        with acting_as(mgr_home):
            st_mid = team.load()
            assert st_mid is not None
            self.assertEqual(len(st_mid["outbox"]), 2)  # 2nd key msg + member list left
            team.sync(st_mid)
            self.assertEqual(st_mid["outbox"], [])

        with acting_as(asha_home):
            ash = team.load()
            assert ash is not None
            team.sync(ash)
            self.assertEqual(ash["keys"]["team"][0], st_mid["keys"]["team"][0])

    def test_mistyped_confirmation_changes_nothing(self) -> None:
        mgr_home = self._new_home("mgr")
        self._create_team(mgr_home)
        ravi_tok = self.fake.add_bot("RaviBot", perms=MEMBER_PERMS)
        self._invite_member(mgr_home, "Ravi", "Developer", ravi_tok, confirm_new_role=True)

        with acting_as(mgr_home):
            before = team.load()
            rc_rem, _ = _run_cli(["remove"], answers=["Ravi", "Rvi"])
            self.assertEqual(rc_rem, 1)
            self.assertEqual(team.load(), before)

            rc_lv, _ = _run_cli(["leave"], answers=["WrongName"])
            self.assertEqual(rc_lv, 1)
            self.assertEqual(team.load(), before)

    def test_no_token_is_ever_printed(self) -> None:
        mgr_home = self._new_home("mgr")
        mgr_tok, create_lines = self._create_team(mgr_home)
        ravi_tok = self.fake.add_bot("RaviBot", perms=MEMBER_PERMS)
        code, invite_lines = self._invite_member(mgr_home, "Ravi", "Developer", ravi_tok, confirm_new_role=True)
        with acting_as(mgr_home):
            rc_rem, rem_lines = _run_cli(["remove"], answers=["Ravi", "Ravi"])
            self.assertEqual(rc_rem, 0)
            rc_lv, lv_lines = _run_cli(["leave"], answers=["Acme"])
            self.assertEqual(rc_lv, 0)

        for tok in (mgr_tok, ravi_tok):
            for line in create_lines + rem_lines + lv_lines:
                self.assertNotIn(tok, line)
            for line in invite_lines:
                if line.strip() != code:
                    self.assertNotIn(tok, line)


class TestTeamCliUnit(_TeamCliTestsMixin, unittest.TestCase):
    """Non-socket tests routing FakeDiscord directly through relay_urlopen."""

    def setUp(self) -> None:
        self.fake = FakeDiscord()
        p = patch.object(discord_api, "relay_urlopen", side_effect=_make_inmemory_urlopen(self.fake))
        p.start()
        self.addCleanup(p.stop)

    def test_usage_interrupts_and_non_manager(self) -> None:
        rc_empty, lines_empty = _run_cli([])
        self.assertEqual(rc_empty, 2)
        for cmd in ("create", "invite", "remove", "leave"):
            self.assertIn(cmd, "\n".join(lines_empty))

        rc_bad, lines_bad = _run_cli(["unknown"])
        self.assertEqual(rc_bad, 2)
        for cmd in ("create", "invite", "remove", "leave"):
            self.assertIn(cmd, "\n".join(lines_bad))

        for exc in (KeyboardInterrupt, EOFError):
            lines: list[str] = []
            rc = team_cli.main(
                ["create"],
                ask=lambda _="": "",
                ask_hidden=lambda _="": (_ for _ in ()).throw(exc()),
                out=lines.append,
            )
            self.assertEqual(rc, 1)
            self.assertEqual(lines[-1], "Stopped.")

        # Non-manager gets "Only the manager of Acme can do this."
        mgr_home = self._new_home("mgr")
        ravi_home = self._new_home("ravi")
        self._create_team(mgr_home)
        ravi_tok = self.fake.add_bot("RaviBot", perms=MEMBER_PERMS)
        ravi_code, _ = self._invite_member(mgr_home, "Ravi", "Developer", ravi_tok, confirm_new_role=True)
        self._join_with_code(ravi_home, ravi_code)

        with acting_as(ravi_home):
            for cmd in ("invite", "remove"):
                rc, lines = _run_cli([cmd])
                self.assertEqual(rc, 1)
                self.assertEqual(lines, ["Only the manager of Acme can do this."])

    def test_token_cleaning_and_retries(self) -> None:
        home = self._new_home("tok")
        mgr_tok = self.fake.add_bot("Meera", perms=MANAGER_PERMS)
        wrapped = f'  "Bot {mgr_tok}"  '

        # 2 bad tokens then wrapped valid token -> succeeds on 3rd try
        with acting_as(home):
            rc, lines = _run_cli(["create"], answers=["Acme", "Meera"], hidden=["bad1", "bad2", wrapped])
        self.assertEqual(rc, 0, "\n".join(lines))
        joined = "\n".join(lines)
        self.assertIn("Nothing will show", joined)
        self.assertEqual(
            joined.count("That token did not work. In the Developer Portal open the bot, choose Bot > Reset Token, and copy the whole token."),
            2,
        )

        # 3 bad tokens -> fails
        home2 = self._new_home("tok_fail")
        with acting_as(home2):
            rc2, lines2 = _run_cli(["create"], answers=["Acme", "Meera"], hidden=["bad1", "bad2", "bad3"])
        self.assertEqual(rc2, 1)
        self.assertEqual(
            "\n".join(lines2).count("That token did not work. In the Developer Portal open the bot, choose Bot > Reset Token, and copy the whole token."),
            3,
        )

    def test_create_multiple_servers_and_reserved_manager_name(self) -> None:
        g1 = self.fake.default_guild
        g2 = self.fake.add_guild("Second Server")
        mgr_tok = self.fake.add_bot("Meera", perms=MANAGER_PERMS, guild=g1)
        mgr_id = self.fake.bot_id(mgr_tok)
        self.fake._guilds[g2]["members"][mgr_id] = MANAGER_PERMS

        home = self._new_home("multi_guild")
        with acting_as(home):
            rc, lines = _run_cli(["create"], answers=["2", "Acme", "Meera"], hidden=[mgr_tok])
            self.assertEqual(rc, 0, "\n".join(lines))
            st = team.load()
            assert st is not None
            self.assertEqual(st["guild"], g2)

        home2 = self._new_home("bad_mgr_name")
        mgr_tok2 = self.fake.add_bot("Mgr2", perms=MANAGER_PERMS, guild=self.fake.add_guild("G3"))
        with acting_as(home2):
            rc2, _ = _run_cli(["create"], answers=["Acme", "Manager"], hidden=[mgr_tok2])
            self.assertEqual(rc2, 1)

    def test_invite_checks_intent_and_perms_and_existing_role_spelling(self) -> None:
        mgr_home = self._new_home("mgr")
        self._create_team(mgr_home)

        # Member missing intent and Attach Files
        no_attach = MEMBER_PERMS & ~(1 << 15)
        bad_tok = self.fake.add_bot("BadBot", perms=no_attach, intent=False)
        with acting_as(mgr_home):
            rc, lines = _run_cli(["invite"], answers=["Ravi", "Developer", "yes"], hidden=[bad_tok])
        self.assertEqual(rc, 1)
        joined = "\n".join(lines)
        self.assertIn("Message Content", joined)
        self.assertIn("Attach Files", joined)

        # Add Developer role with Ravi, then remove Ravi so no member has Developer anymore
        ravi_tok = self.fake.add_bot("RaviBot", perms=MEMBER_PERMS)
        self._invite_member(mgr_home, "Ravi", "Developer", ravi_tok, confirm_new_role=True)
        dev2_tok = self.fake.add_bot("Dev2Bot", perms=MEMBER_PERMS)
        # Typing "  developer  " uses existing member's spelling "Developer"
        code2, _ = self._invite_member(mgr_home, "DevTwo", "  developer  ", dev2_tok, confirm_new_role=False)
        self.assertEqual(team.parse_code(code2)["r"], "Developer")

        # Remove both developers; now no member has developer, so new spelling is used
        with acting_as(mgr_home):
            self.assertEqual(_run_cli(["remove"], answers=["Ravi", "Ravi"])[0], 0)
            self.assertEqual(_run_cli(["remove"], answers=["DevTwo", "DevTwo"])[0], 0)
        dev3_tok = self.fake.add_bot("Dev3Bot", perms=MEMBER_PERMS)
        code3, _ = self._invite_member(mgr_home, "DevThree", "Dev Lead", dev3_tok, confirm_new_role=True)
        self.assertEqual(team.parse_code(code3)["r"], "Dev Lead")
        # Remove DevThree and re-invite into "dev-lead" with another spelling -> uses typed spelling since no member has it
        with acting_as(mgr_home):
            self.assertEqual(_run_cli(["remove"], answers=["DevThree", "DevThree"])[0], 0)
        dev4_tok = self.fake.add_bot("Dev4Bot", perms=MEMBER_PERMS)
        code4, _ = self._invite_member(mgr_home, "DevFour", "dev-lead", dev4_tok, confirm_new_role=False)
        self.assertEqual(team.parse_code(code4)["r"], "dev-lead")
        # Invite code includes ALL keys of team and role, newest first
        with acting_as(mgr_home):
            st = team.load()
            assert st is not None
            p4 = team.parse_code(code4)
            self.assertEqual(p4["k"]["team"], st["keys"]["team"])
            self.assertEqual(p4["k"]["dev-lead"], st["keys"]["dev-lead"])
            self.assertGreaterEqual(len(p4["k"]["team"]), 4)

    def test_invite_sync_failure_still_prints_code(self) -> None:
        mgr_home = self._new_home("mgr")
        self._create_team(mgr_home)
        with acting_as(mgr_home):
            st = team.load()
            assert st is not None
            tch = st["channels"]["team"]
        ravi_tok = self.fake.add_bot("RaviBot", perms=MEMBER_PERMS)
        self.fake.fail_next("POST", f"/channels/{tch}/messages", 500, count=1)
        with acting_as(mgr_home):
            rc, lines = _run_cli(["invite"], answers=["Ravi", "Developer", "yes"], hidden=[ravi_tok])
        self.assertEqual(rc, 0, "\n".join(lines))
        code = _extract_code(lines)
        self.assertEqual(team.parse_code(code)["n"], "Ravi")
        self.assertIn("next time the manager's Claude Code is open", "\n".join(lines))

    def test_remove_403_kick_and_non_404_disallow_and_manager_protected(self) -> None:
        mgr_home = self._new_home("mgr")
        self._create_team(mgr_home)
        ravi_tok = self.fake.add_bot("RaviBot", perms=MEMBER_PERMS)
        self._invite_member(mgr_home, "Ravi", "Developer", ravi_tok, confirm_new_role=True)

        with acting_as(mgr_home):
            st = team.load()
            assert st is not None
            ravi_id = next(bid for bid in st["members"] if bid != st["manager"])
            # Manager cannot be removed
            rc_mgr, lines_mgr = _run_cli(["remove"], answers=["Meera"])
            self.assertEqual(rc_mgr, 1)
            self.assertIn("manager", "\n".join(lines_mgr).lower())

            # Disallow fails with 500 -> stop before changing keys, nothing changed
            before = team.load()
            self.fake.fail_next("DELETE", f"/channels/{st['channels']['team']}/permissions/{ravi_id}", 500, count=1)
            rc_dis, lines_dis = _run_cli(["remove"], answers=["Ravi", "Ravi"])
            self.assertEqual(rc_dis, 1)
            self.assertIn("still in the team", "\n".join(lines_dis))
            self.assertIn("Run remove again", "\n".join(lines_dis))
            self.assertEqual(team.load(), before)

            # Kick gives 403 -> go on, say Server Settings > Members
            self.fake.fail_next("DELETE", f"/guilds/{st['guild']}/members/{ravi_id}", 403, count=1)
            rc_kick, lines_kick = _run_cli(["remove"], answers=["Ravi", "Ravi"])
            self.assertEqual(rc_kick, 0, "\n".join(lines_kick))
            self.assertIn(
                "Discord did not remove Ravi's bot from the server. Their access is closed, but please also remove the bot in Discord: Server Settings > Members.",
                "\n".join(lines_kick),
            )
            after = team.load()
            assert after is not None
            self.assertNotIn(ravi_id, after["members"])

    def test_remove_continues_on_kick_500_and_status_0(self) -> None:
        mgr_home = self._new_home("mgr")
        asha_home = self._new_home("asha")
        self._create_team(mgr_home)
        ravi_tok = self.fake.add_bot("RaviBot", perms=MEMBER_PERMS)
        self._invite_member(mgr_home, "Ravi", "Developer", ravi_tok, confirm_new_role=True)
        asha_tok = self.fake.add_bot("AshaBot", perms=MEMBER_PERMS)
        asha_code, _ = self._invite_member(mgr_home, "Asha", "Tester", asha_tok, confirm_new_role=True)
        self._join_with_code(asha_home, asha_code)

        with acting_as(mgr_home):
            st0 = team.load()
            assert st0 is not None
            ravi_id = next(bid for bid, info in st0["members"].items() if info["name"] == "Ravi")
            asha_id = next(bid for bid, info in st0["members"].items() if info["name"] == "Asha")
            old_team_key = st0["keys"]["team"][0]
            old_dev_key = st0["keys"]["developer"][0]

            # 500 on kick -> keys changed, member gone, hint printed
            self.fake.fail_next("DELETE", f"/guilds/{st0['guild']}/members/{ravi_id}", 500, count=1)
            rc1, lines1 = _run_cli(["remove"], answers=["Ravi", "Ravi"])
            self.assertEqual(rc1, 0, "\n".join(lines1))
            self.assertIn(
                "Discord did not remove Ravi's bot from the server. Their access is closed, but please also remove the bot in Discord: Server Settings > Members.",
                "\n".join(lines1),
            )
            st1 = team.load()
            assert st1 is not None
            self.assertNotIn(ravi_id, st1["members"])
            self.assertNotEqual(st1["keys"]["team"][0], old_team_key)
            self.assertNotEqual(st1["keys"]["developer"][0], old_dev_key)

        with acting_as(asha_home):
            ash = team.load()
            assert ash is not None
            team.sync(ash)
            self.assertEqual(ash["keys"]["team"][0], st1["keys"]["team"][0])

        # status 0 on kick -> keys changed, member gone, hint printed
        with acting_as(mgr_home):
            self.fake.drop_next("DELETE", f"/guilds/{st1['guild']}/members/{asha_id}", count=1, after_handling=False)
            rc2, lines2 = _run_cli(["remove"], answers=["Asha", "Asha"])
            self.assertEqual(rc2, 0, "\n".join(lines2))
            self.assertIn(
                "Discord did not remove Asha's bot from the server. Their access is closed, but please also remove the bot in Discord: Server Settings > Members.",
                "\n".join(lines2),
            )
            st2 = team.load()
            assert st2 is not None
            self.assertNotIn(asha_id, st2["members"])
            self.assertNotEqual(st2["keys"]["team"][0], st1["keys"]["team"][0])

    def test_leave_damaged_team_file(self) -> None:
        mgr_home = self._new_home("mgr")
        self._create_team(mgr_home)
        mem_tok = self.fake.add_bot("RaviBot", perms=MEMBER_PERMS)
        code, _ = self._invite_member(mgr_home, "Ravi", "Developer", mem_tok, confirm_new_role=True)

        home = self._new_home("damaged")
        damaged_bytes = b"{not valid json - manager keys backup"
        with acting_as(home):
            p = team.team_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_bytes(damaged_bytes)

            # Wrong answer -> nothing changed, returns 1
            rc_bad, lines_bad = _run_cli(["leave"], answers=["nope"])
            self.assertEqual(rc_bad, 1)
            joined_bad = "\n".join(lines_bad)
            self.assertIn(f"The team file on this laptop is damaged: {p}", joined_bad)
            self.assertIn("If you are the manager and have a backup, stop here and put the backup back.", joined_bad)
            self.assertIn("Type leave to move the damaged file away: ", joined_bad)
            self.assertIn("Nothing was changed.", joined_bad)
            self.assertTrue(p.exists())
            self.assertEqual(p.read_bytes(), damaged_bytes)

            # Right answer -> moves to team.damaged-<unix time>.json, content unchanged, load() is None
            rc_ok, lines_ok = _run_cli(["leave"], answers=["leave"])
            self.assertEqual(rc_ok, 0, "\n".join(lines_ok))
            self.assertFalse(p.exists())
            self.assertIsNone(team.load())
            moved = list(p.parent.glob("team.damaged-*.json"))
            self.assertEqual(len(moved), 1)
            self.assertEqual(moved[0].read_bytes(), damaged_bytes)
            self.assertIn(str(moved[0]), "\n".join(lines_ok))

            # If the damaged file disappears/changes while waiting for confirmation -> refuses safely
            p.write_bytes(damaged_bytes)

            def ask_and_fix(prompt: str = "") -> str:
                p.unlink()
                return "leave"

            changed_lines: list[str] = []
            rc_chg = team_cli.main(["leave"], ask=ask_and_fix, out=changed_lines.append)
            self.assertEqual(rc_chg, 1)
            self.assertIn("The team file changed while waiting. Nothing was changed.", "\n".join(changed_lines))

            # Joining works afterward
            joined_msg = team.t_team_join(code, confirm_team="Acme")
            self.assertIn("Joined team Acme as Ravi (Developer).", joined_msg)
            st = team.load()
            assert st is not None
            self.assertEqual(st["team"], "Acme")

    def test_confirmations_accept_decomposed_unicode(self) -> None:
        mgr_home = self._new_home("mgr_nfc")
        self._create_team(mgr_home, team_name="José", mgr_name="Meera")
        ravi_tok = self.fake.add_bot("JoseBot", perms=MEMBER_PERMS)
        self._invite_member(mgr_home, "José", "Developer", ravi_tok, confirm_new_role=True)

        decomposed = unicodedata.normalize("NFD", "José")
        self.assertNotEqual(decomposed, "José")

        with acting_as(mgr_home):
            rc_rem, lines_rem = _run_cli(["remove"], answers=["José", decomposed])
            self.assertEqual(rc_rem, 0, "\n".join(lines_rem))
            st = team.load()
            assert st is not None
            self.assertEqual(len(st["members"]), 1)

            rc_lv, lines_lv = _run_cli(["leave"], answers=[decomposed])
            self.assertEqual(rc_lv, 0, "\n".join(lines_lv))
            self.assertIsNone(team.load())

    def test_leave_keeps_extra_files_in_team_dir(self) -> None:
        mgr_home = self._new_home("mgr")
        self._create_team(mgr_home)
        with acting_as(mgr_home):
            team_dir = team.team_path().parent
            extra = team_dir / "keep_me.txt"
            extra.write_text("hi", encoding="utf-8")
            rc, lines = _run_cli(["leave"], answers=["Acme"])
            self.assertEqual(rc, 0, "\n".join(lines))
            self.assertIn("You hold the only copy of the team's keys. Nobody can be invited or removed after this.", "\n".join(lines))
            self.assertFalse(team.team_path().exists())
            self.assertTrue(extra.exists())

        # Empty team folder is removed when leave completes
        mgr_home2 = self._new_home("mgr2")
        self.fake = FakeDiscord()
        with patch.object(discord_api, "relay_urlopen", side_effect=_make_inmemory_urlopen(self.fake)):
            self._create_team(mgr_home2)
            with acting_as(mgr_home2):
                team_dir2 = team.team_path().parent
                rc2, _ = _run_cli(["leave"], answers=["Acme"])
                self.assertEqual(rc2, 0)
                self.assertFalse(team_dir2.exists())

    def test_subprocess_entry_from_another_folder(self) -> None:
        cli_path = str(Path(__file__).resolve().parent.parent / "server" / "team_cli.py")
        home = self._new_home("subproc")
        env = dict(os.environ, BRIDGE_HOME=str(home))
        res = subprocess.run(
            [sys.executable, cli_path],
            cwd=tempfile.gettempdir(),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        self.assertEqual(res.returncode, 2)
        for cmd in ("create", "invite", "remove", "leave"):
            self.assertIn(cmd, res.stdout)

    def test_create_sync_failure_still_succeeds(self) -> None:
        home = self._new_home("create_sync_fail")
        mgr_tok = self.fake.add_bot("Meera", perms=MANAGER_PERMS)
        with acting_as(home), patch.object(team, "sync", side_effect=DiscordError(0, "offline")):
            rc, lines = _run_cli(["create"], answers=["Acme", "Meera"], hidden=[mgr_tok])
            self.assertEqual(rc, 0, "\n".join(lines))
            joined = "\n".join(lines)
            self.assertIn("Team Acme is ready.", joined)
            self.assertIn("the next time Claude Code is open", joined)
            st = team.load()
            assert st is not None
            self.assertEqual(len(st["outbox"]), 1)


class TestTeamCliFake(_TeamCliTestsMixin, unittest.TestCase):
    """Integration tests for server/team_cli.py against real socket FakeDiscord."""

    def setUp(self) -> None:
        self.fake = FakeDiscord()
        self.fake.start()
        self.addCleanup(self.fake.stop)
        p = patch.object(discord_api, "API", self.fake.url)
        p.start()
        self.addCleanup(p.stop)


if __name__ == "__main__":
    unittest.main()
