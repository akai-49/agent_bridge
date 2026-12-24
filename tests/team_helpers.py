"""Helpers for team mode tests."""
from __future__ import annotations

from contextlib import contextmanager
import os
from pathlib import Path
import tempfile
from typing import Iterator
from unittest.mock import patch

import server.discord_api as discord_api
import server.team as team
from tests.fake_discord import FakeDiscord


@contextmanager
def acting_as(home: Path | str) -> Iterator[None]:
    """Temporarily set BRIDGE_HOME to home and restore it on exit."""
    prev = os.environ.get("BRIDGE_HOME")
    os.environ["BRIDGE_HOME"] = str(home)
    try:
        yield
    finally:
        if prev is None:
            os.environ.pop("BRIDGE_HOME", None)
        else:
            os.environ["BRIDGE_HOME"] = prev


def make_team(fake: FakeDiscord, *people: tuple[str, str]) -> dict[str, Path]:
    """Create bots, channels, and state files for a test team (manager Meera + people)."""
    root = Path(tempfile.mkdtemp(prefix="ab_team_"))
    guild = fake.default_guild

    mgr_tok = fake.add_bot("Meera", perms=discord_api.MANAGER_PERMS, guild=guild)
    mgr_id = fake.bot_id(mgr_tok)

    member_specs: list[tuple[str, str, str, str, str]] = []
    for name, role in people:
        tok = fake.add_bot(name, perms=discord_api.MEMBER_PERMS, guild=guild)
        bid = fake.bot_id(tok)
        member_specs.append((name, role, team.slug(role), tok, bid))

    all_ids = [mgr_id] + [bid for _, _, _, _, bid in member_specs]
    role_members: dict[str, list[str]] = {}
    for _, _, rslug, _, bid in member_specs:
        role_members.setdefault(rslug, []).append(bid)

    with patch.object(discord_api, "API", fake.url):
        mgr_bot = discord_api.Bot(mgr_tok)
        team_ch = mgr_bot.create_channel(guild, "team", all_ids)
        role_channels: dict[str, str] = {}
        for rslug, bids in role_members.items():
            if rslug != "team":
                role_channels[rslug] = mgr_bot.create_channel(guild, rslug, [mgr_id] + bids)
            else:
                role_channels[rslug] = team_ch

    team_key = team.new_key()
    role_keys = {rslug: team.new_key() for rslug in role_channels}
    personals = {bid: team.new_key() for _, _, _, _, bid in member_specs}

    members: dict[str, dict[str, str]] = {
        mgr_id: {"name": "Meera", "role": "Manager"},
    }
    for name, role, _, _, bid in member_specs:
        members[bid] = {"name": name, "role": role}

    homes: dict[str, Path] = {}

    mgr_home = root / "Meera"
    mgr_channels = {"team": team_ch}
    mgr_channels.update(role_channels)
    mgr_keys = {"team": [team_key]}
    for rslug, rkey in role_keys.items():
        mgr_keys[rslug] = [rkey]
    mgr_state = {
        "v": 1,
        "team": "Acme",
        "guild": guild,
        "manager": mgr_id,
        "token": mgr_tok,
        "me": {"id": mgr_id, "name": "Meera", "role": "Manager"},
        "personal": None,
        "channels": mgr_channels,
        "keys": mgr_keys,
        "members": {bid: dict(info) for bid, info in members.items()},
        "personals": dict(personals),
        "cursors": {},
        "listed": True,
        "inbox": [],
        "outbox": [],
        "skipped": 0,
        "synced_at": 0,
        "seen": [],
    }
    with acting_as(mgr_home):
        team.save(mgr_state)
    homes["Meera"] = mgr_home

    for idx, (name, role, rslug, tok, bid) in enumerate(member_specs):
        mem_home = root / f"{idx}_{rslug}"
        mem_channels = {"team": team_ch, rslug: role_channels[rslug]}
        mem_keys = {"team": [team_key]}
        if rslug != "team":
            mem_keys[rslug] = [role_keys[rslug]]
        mem_state = {
            "v": 1,
            "team": "Acme",
            "guild": guild,
            "manager": mgr_id,
            "token": tok,
            "me": {"id": bid, "name": name, "role": role},
            "personal": personals[bid],
            "channels": mem_channels,
            "keys": mem_keys,
            "members": {k: dict(v) for k, v in members.items()},
            "cursors": {},
            "listed": True,
            "inbox": [],
            "outbox": [],
            "skipped": 0,
            "synced_at": 0,
            "seen": [],
        }
        with acting_as(mem_home):
            team.save(mem_state)
        homes[name] = mem_home

    return homes


def make_invite(fake: FakeDiscord, mgr_home: Path, name: str, role: str) -> str:
    """Create a member bot, update manager state + Discord, and return a brt1 invite code."""
    with acting_as(mgr_home):
        mgr = team.load()
        assert mgr is not None
        guild = mgr["guild"]
        tok = fake.add_bot(name, perms=discord_api.MEMBER_PERMS, guild=guild)
        bid = fake.bot_id(tok)
        rslug = team.slug(role)
        personal = team.new_key()

        mgr_bot = discord_api.Bot(mgr["token"])
        team_ch = mgr["channels"]["team"]
        mgr_bot.allow(team_ch, bid)
        if rslug not in mgr["channels"]:
            mgr["channels"][rslug] = mgr_bot.create_channel(guild, rslug, [mgr["manager"], bid])
            mgr["keys"][rslug] = [team.new_key()]
        elif rslug != "team":
            mgr_bot.allow(mgr["channels"][rslug], bid)

        mgr["members"][bid] = {"name": name, "role": role}
        mgr.setdefault("personals", {})[bid] = personal
        mgr["outbox"].append([team_ch, team.pack(mgr["keys"]["team"][0], team_ch, mgr["manager"], team.member_list(mgr))])
        team.save(mgr)
        team.sync(mgr)

        return team.make_code(
            {
                "t": tok,
                "g": guild,
                "b": bid,
                "m": mgr["manager"],
                "T": mgr["team"],
                "n": name,
                "r": role,
                "c": {"team": team_ch, rslug: mgr["channels"][rslug]},
                "k": {"team": list(mgr["keys"]["team"]), rslug: list(mgr["keys"][rslug])},
                "p": personal,
            }
        )
