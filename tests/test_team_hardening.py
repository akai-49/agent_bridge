"""Team mode: failures that only show up in long real use."""
import json
import os
import shutil
import signal
import ssl
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

import server.discord_api as discord_api
import server.store as store
import server.team as team
from server.discord_api import DiscordError
from server.store import BridgeError
from tests.team_helpers import acting_as

ROOT = Path(__file__).resolve().parent.parent
STATE = {
    "v": 1, "team": "Acme", "guild": "1", "manager": "10", "token": "tok", "personal": "p",
    "me": {"id": "20", "name": "Ravi", "role": "Developer"},
    "channels": {"team": "100", "developer": "200"}, "keys": {"team": ["kt"], "developer": ["kd"]},
    "members": {"10": {"name": "Meera", "role": "Manager"}, "20": {"name": "Ravi", "role": "Developer"},
                "30": {"name": "Asha", "role": "Tester"}, "40": {"name": "Dev", "role": "Developer"}},
    "cursors": {}, "listed": True, "inbox": [], "outbox": [], "skipped": 0, "synced_at": 0, "seen": [],
}


class Bot:
    def __init__(self, refuse=None, pages=None):
        self.refuse, self.pages, self.posted, self.deadline = refuse or {}, pages or {}, [], None

    def post(self, ch, text):
        if ch in self.refuse:
            raise DiscordError(self.refuse[ch], "refused")
        self.posted.append((ch, text))
        return "1"

    def fetch_after(self, ch, after, deadline):
        return self.pages.get(ch, []), True

    def me(self):
        return {"id": "20"}

    def app(self):
        return {"flags": 1 << 19}

    def request(self, *a, **k):
        return []


class TestHardening(unittest.TestCase):
    def setUp(self):
        self.home = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.home, True)
        ctx = acting_as(self.home)
        ctx.__enter__()
        self.addCleanup(ctx.__exit__, None, None, None)
        self.state = json.loads(json.dumps(STATE))

    def use(self, bot):
        p = patch.object(discord_api, "Bot", return_value=bot)
        p.start()
        self.addCleanup(p.stop)
        return bot

    def test_one_refused_channel_does_not_block_the_others(self):
        self.state["outbox"] = [["200", "a"], ["200", "b"], ["100", "c"], ["100", "d"]]
        bot = Bot(refuse={"200": 403})
        self.assertEqual(team.flush_outbox(self.state, bot)["200"].status, 403)
        self.assertEqual(bot.posted, [("100", "c"), ("100", "d")])
        self.assertEqual(self.state["outbox"], [["200", "a"], ["200", "b"]])

    def test_offline_stops_at_the_first_failure(self):
        self.state["outbox"] = [["200", "a"], ["100", "c"]]
        bot = Bot(refuse={"200": 0})
        self.assertEqual(team.flush_outbox(self.state, bot)["200"].status, 0)
        self.assertEqual(bot.posted, [])

    def test_send_says_so_when_discord_refuses(self):
        team.save(self.state)
        self.use(Bot(refuse={"200": 403}))
        with self.assertRaisesRegex(BridgeError, "did not accept the message to Dev. It was not sent"):
            team.t_team_send("Dev", "hi")
        self.assertEqual(team.load()["outbox"], [])

    def test_inbox_is_in_time_order_across_channels(self):
        msg = lambda i, ch, key, to: {"id": i, "author": "10", "ts": int(i), "text": team.pack(
            key, ch, "10", {"k": "msg", "to": to, "text": "m" + i})}
        self.use(Bot(pages={"100": [msg("9", "100", "kt", "everyone"), msg("11", "100", "kt", "20")],
                            "200": [msg("8", "200", "kd", "20"), msg("10", "200", "kd", "developer")]}))
        team.sync(self.state)
        self.assertEqual([m["text"] for m in self.state["inbox"]], ["m8", "m9", "m10", "m11"])

    def test_rejoining_with_another_role_drops_the_old_role_channel(self):
        team.save(self.state)
        self.use(Bot())
        code = team.make_code({"t": "tok2", "g": "1", "b": "20", "m": "10", "T": "Acme", "n": "Ravi", "r": "Tester",
                               "c": {"team": "100", "tester": "300"}, "k": {"team": ["kt"], "tester": ["ks"]}, "p": "p2"})
        team.t_team_join(code, "Acme")
        st = team.load()
        self.assertEqual(st["channels"], {"team": "100", "tester": "300"})
        self.assertEqual(st["keys"], {"team": ["kt"], "tester": ["ks"]})

    def post(self, mid, ch, key, body, author="10"):
        return {"id": mid, "author": author, "ts": int(mid), "text": team.pack(key, ch, author, body)}

    def members(self, mid, key, *ids):
        return self.post(mid, "100", key, {"k": "members", "team": "Acme", "members": {i: STATE["members"][i] for i in ids}})

    def test_role_messages_from_before_the_invite_are_not_delivered(self):
        self.state.update(listed=False, members={})
        role = [self.post(i, "200", "kd", {"k": "msg", "to": "developer", "text": "m" + i}, "40") for i in ("50", "70")]
        self.use(Bot(pages={"100": [self.members("40", "kt", "10", "40"), self.members("60", "kt", "10", "20", "40"),
                                    self.members("80", "kt", "10", "20", "30", "40")], "200": role}))
        team.sync(self.state)
        self.assertEqual([m["text"] for m in self.state["inbox"]], ["m70"])

    def test_role_messages_sent_while_removed_are_not_delivered(self):
        role = [self.post(i, "200", "kd", {"k": "msg", "to": "developer", "text": "m" + i}, "40") for i in ("50", "70")]
        self.use(Bot(pages={"100": [self.members("45", "kt", "10", "40"), self.members("60", "kt", "10", "20", "40")], "200": role}))
        team.sync(self.state)
        self.assertEqual([m["text"] for m in self.state["inbox"]], ["m70"])

    def test_message_that_arrives_before_its_key_is_opened_later(self):
        early = self.post("101", "100", "kt2", {"k": "msg", "to": "everyone", "text": "urgent"}, "40")
        key = {"id": "102", "author": "10", "ts": 102,
               "text": team.pack_keys("p", "100", "10", "20", {"team": "kt2"})}
        for batches in ([[early, key]], [[early], [key]]):
            state = json.loads(json.dumps(STATE))
            for batch in batches:
                with patch.object(discord_api, "Bot", return_value=Bot(pages={"100": batch})):
                    team.sync(state)
                state = team.load()
            self.assertEqual([m["text"] for m in state["inbox"]], ["urgent"])
            self.assertEqual((state["skipped"], state["unopened"]), (0, []))

    def test_late_key_never_brings_back_an_old_member_list(self):
        key = {"id": "103", "author": "10", "ts": 103,
               "text": team.pack_keys("p", "100", "10", "20", {"team": "kt2"})}
        self.use(Bot(pages={"100": [self.members("101", "kt2", "10", "20"), self.members("102", "kt", "10", "20", "30"), key]}))
        team.sync(self.state)
        self.assertEqual(set(self.state["members"]), {"10", "20", "30"})

    def test_rejoining_with_another_role_drops_messages_it_can_never_send(self):
        self.state["outbox"] = [["200", "stuck"], ["100", "fine"]]
        team.save(self.state)
        bot = self.use(Bot(refuse={"200": 403}))
        code = team.make_code({"t": "tok2", "g": "1", "b": "20", "m": "10", "T": "Acme", "n": "Ravi", "r": "Tester",
                               "c": {"team": "100", "tester": "300"}, "k": {"team": ["kt"], "tester": ["ks"]}, "p": "p2"})
        reply = team.t_team_join(code, "Acme")
        self.assertEqual(bot.posted, [("100", "fine")])
        self.assertEqual(team.load()["outbox"], [])
        self.assertIn("1 unsent message to your old role was dropped", reply)
        self.assertNotIn("Could not reach", reply)

    def test_unusable_token_counts_as_rejected_and_is_not_shown(self):
        for tok in ("tok1\ntok2", "\u201ctok\u201d", "a b", ""):
            with self.assertRaises(DiscordError) as e:
                discord_api.Bot(tok).me()
            self.assertEqual(e.exception.status, 401)
            self.assertNotIn("tok1", str(e.exception))

    def test_open_monitor_means_no_network_at_the_prompt(self):
        team.save(self.state)
        rounds = []

        def one_round(_):
            rounds.append(1)
            if len(rounds) == 2:
                raise KeyboardInterrupt
        self.use(Bot(refuse={}))
        with patch.object(team, "sync", side_effect=DiscordError(0, "offline")) as sync:
            with self.assertRaises(KeyboardInterrupt):
                team.watch(sleep=one_round)
            self.assertEqual(sync.call_count, 1)
            team.prompt_notice()
            self.assertEqual(sync.call_count, 1)

    def test_missing_certificates_get_their_own_message(self):
        err = urllib.error.URLError(ssl.SSLCertVerificationError("no certs"))
        with patch.object(discord_api, "relay_urlopen", side_effect=err):
            with self.assertRaisesRegex(DiscordError, "Install Certificates.command") as e:
                discord_api.Bot("tok").me()
        self.assertEqual(e.exception.status, 0)

    def test_state_reaches_the_disk_before_it_replaces_the_old_one(self):
        order = []
        real = os.replace
        with patch("os.fsync", side_effect=lambda fd: order.append("fsync")), \
             patch("os.replace", side_effect=lambda a, b: (order.append("replace"), real(a, b))):
            store.secure_jwrite(self.home / "x.json", {"a": 1})
        self.assertEqual(order, ["fsync", "replace"])

    @unittest.skipIf(os.name == "nt", "POSIX process tree")
    def test_monitor_stops_when_claude_dies_behind_a_shell(self):
        # claude -> shell -> team.py watch: the shell survives when claude is killed.
        code = ("import sys; sys.path.insert(0, %r); import server.team as t; t._WATCH_INTERVAL = 0.2; t.watch()" % str(ROOT))
        script = self.home / "w.py"
        script.write_text(code)
        claude = subprocess.Popen([sys.executable, "-c",
                                   "import subprocess,sys,time; p=subprocess.Popen(['/bin/sh','-c',sys.argv[1]]); time.sleep(60)",
                                   f"'{sys.executable}' '{script}' & echo $! > '{self.home}/pid'; wait"])
        self.addCleanup(claude.wait)
        self.addCleanup(claude.kill)
        pid_file = self.home / "pid"
        for _ in range(50):
            if pid_file.exists() and pid_file.read_text().strip():
                break
            time.sleep(0.05)
        pid = int(pid_file.read_text())
        time.sleep(1.0)
        os.kill(pid, 0)  # still running while claude lives
        claude.send_signal(signal.SIGKILL)
        for _ in range(60):
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            time.sleep(0.05)
        os.kill(pid, signal.SIGKILL)
        self.fail("the monitor kept running")


if __name__ == "__main__":
    unittest.main()
