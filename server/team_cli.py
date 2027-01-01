#!/usr/bin/env python3
"""Terminal commands for creating and managing an agent-bridge team over Discord.

Python 3.9+ compatible, standard library only.
"""
from __future__ import annotations

import getpass
from pathlib import Path
import sys
import time
from typing import Callable
import unicodedata

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # allow running as a script

import server.discord_api as discord_api
from server.store import BridgeError, replace, utf8_stdio
import server.team as team

_RESERVED_SLUGS = frozenset({"team", "everyone", "manager"})
_TOKEN_RETRY_MSG = (
    "That token did not work. In the Developer Portal open the bot, "
    "choose Bot > Reset Token, and copy the whole token."
)
_USAGE = "Usage: team_cli.py create | invite | remove | leave"


def _clean_token(raw: str) -> str:
    s = raw.strip().strip("\"'").strip()
    if len(s) >= 4 and s[:4].lower() == "bot ":
        s = s[4:].strip().strip("\"'").strip()
    return s


def _ask_token(
    prompt: str,
    ask_hidden: Callable[[str], str],
    out: Callable[[str], None],
) -> tuple[str, discord_api.Bot, dict]:
    out("Nothing will show while you paste the token.")
    for attempt in range(3):
        tok = _clean_token(ask_hidden(prompt))
        if not tok:
            if attempt == 2:
                raise BridgeError(_TOKEN_RETRY_MSG)
            out(_TOKEN_RETRY_MSG)
            continue
        bot = discord_api.Bot(tok, max_wait=60)
        try:
            me = bot.me()
            return tok, bot, me
        except discord_api.DiscordError as e:
            if e.status == 401:
                if attempt == 2:
                    raise BridgeError(_TOKEN_RETRY_MSG) from None
                out(_TOKEN_RETRY_MSG)
                continue
            raise
    raise BridgeError(_TOKEN_RETRY_MSG)


def _require_manager(state: dict | None) -> dict:
    if state is None:
        raise BridgeError("This laptop is not in a team yet. Run create first.")
    if state["me"]["id"] != state["manager"]:
        raise BridgeError(f"Only the manager of {state['team']} can do this.")
    return state


def _bot_problems(app: dict, guild: dict | None, need_perms: int, not_in_msg: str) -> list[str]:
    problems: list[str] = []
    if not discord_api.has_message_content(app):
        problems.append(
            "Message Content Intent is turned off in the Developer Portal (Bot > Privileged Gateway Intents)."
        )
    if guild is None:
        problems.append(not_in_msg)
    else:
        missing = discord_api.missing_permissions(guild["permissions"], need_perms)
        if missing:
            problems.append(f"Missing permissions in {guild['name']}: {', '.join(missing)}.")
    return problems


def _choose_guild(
    guilds: list[dict],
    ask: Callable[[str], str],
    out: Callable[[str], None],
) -> dict:
    if len(guilds) == 1:
        return guilds[0]
    out("Your bot is in more than one Discord server:")
    for idx, g in enumerate(guilds, 1):
        out(f"  {idx}. {g['name']}")
    for _ in range(3):
        raw = ask(f"Choose a server (1-{len(guilds)}): ").strip()
        if raw.isdigit():
            pos = int(raw)
            if 1 <= pos <= len(guilds):
                return guilds[pos - 1]
        out(f"Please enter a number from 1 to {len(guilds)}.")
    raise BridgeError("No server was chosen.")


def _existing_roles(state: dict) -> dict[str, str]:
    """Return {role_slug: display_name} for every role channel in state."""
    by_slug: dict[str, str] = {}
    mgr_id = state["manager"]
    for bid, info in state["members"].items():
        if bid == mgr_id:
            continue
        rslug = team.slug(info["role"])
        if rslug not in by_slug:
            by_slug[rslug] = info["role"]
    for ch_slug in state["channels"]:
        if ch_slug != "team" and ch_slug not in by_slug:
            by_slug[ch_slug] = ch_slug
    return by_slug


def _all_role_slugs(state: dict) -> set[str]:
    slugs = {s for s in state["channels"] if s != "team"}
    mgr_id = state["manager"]
    for bid, info in state["members"].items():
        if bid != mgr_id:
            slugs.add(team.slug(info["role"]))
    return slugs


def _find_member_by_slug(state: dict, target_slug: str) -> tuple[str, dict] | None:
    for bid, info in state["members"].items():
        if team.slug(info["name"]) == target_slug:
            return bid, info
    return None


def _resolve_role_spelling(state: dict, typed_role: str, role_slug: str) -> str:
    mgr_id = state["manager"]
    for bid, info in state["members"].items():
        if bid != mgr_id and team.slug(info["role"]) == role_slug:
            return info["role"]
    return typed_role


def _check_invite_state(
    state: dict,
    name: str,
    typed_role: str,
    role_slug: str,
    mem_id: str | None = None,
) -> tuple[str, str, bool]:
    name_slug = team.slug(name)
    if name_slug in _RESERVED_SLUGS:
        raise BridgeError(f'"{name}" cannot be used as a teammate name.')
    if role_slug in _RESERVED_SLUGS:
        raise BridgeError(f'"{typed_role}" is reserved and cannot be used as a role.')
    if name_slug == role_slug:
        raise BridgeError("A person cannot have the same name as their role.")
    if name_slug in _all_role_slugs(state):
        raise BridgeError(f'"{name}" is already a role name.')

    by_name = _find_member_by_slug(state, name_slug)
    if mem_id is not None:
        if mem_id == state["manager"]:
            raise BridgeError("That is the manager's own bot. Use a separate bot for each teammate.")
        by_id = state["members"].get(mem_id)
        if by_id is not None and team.slug(by_id["name"]) != name_slug:
            raise BridgeError(f"That bot is already used by {by_id['name']}.")

    for bid, info in state["members"].items():
        if team.slug(info["name"]) == role_slug and bid != mem_id:
            raise BridgeError(f'"{typed_role}" is already a teammate\'s name.')

    reissue = False
    resolved_name = name
    if by_name is not None:
        old_bid, old_info = by_name
        if team.slug(old_info["role"]) != role_slug:
            raise BridgeError(f'"{old_info["name"]}" is already in the team with role {old_info["role"]}.')
        if mem_id is not None:
            if old_bid != mem_id:
                raise BridgeError(f'Someone named "{old_info["name"]}" is already in the team.')
            reissue = True
            resolved_name = old_info["name"]

    resolved_role = _resolve_role_spelling(state, typed_role, role_slug)
    return resolved_name, resolved_role, reissue


def _cmd_create(
    ask: Callable[[str], str],
    ask_hidden: Callable[[str], str],
    out: Callable[[str], None],
) -> int:
    if team.load() is not None:
        raise BridgeError("This laptop is already in a team. Leave the current team first.")

    token, bot, me = _ask_token("Manager bot token: ", ask_hidden, out)
    mgr_id = str(me["id"])

    app = bot.app()
    guilds = bot.guilds()
    if not guilds:
        problems = _bot_problems(
            app,
            None,
            discord_api.MANAGER_PERMS,
            "The bot is not in any Discord server.",
        )
        raise BridgeError(" ".join(problems))

    guild = _choose_guild(guilds, ask, out)
    guild_id = guild["id"]
    problems = _bot_problems(
        app,
        guild,
        discord_api.MANAGER_PERMS,
        "The bot is not in any Discord server.",
    )
    if problems:
        raise BridgeError(" ".join(problems))

    if any(ch.casefold() == "ab-team" for ch in bot.channel_names(guild_id)):
        raise BridgeError(
            f"Server {guild['name']} already has an ab-team channel. "
            "If it is from an old team that nobody uses, delete the ab- channels in Discord first."
        )

    team_name = team.check_name(ask("Team name: "), "Team name")
    mgr_name = team.check_name(ask("Your name: "), "Your name")
    if team.slug(mgr_name) in _RESERVED_SLUGS:
        raise BridgeError(f'"{mgr_name}" cannot be used as your name.')

    with team.team_lock():
        if team.load() is not None:
            raise BridgeError("This laptop is already in a team. Leave the current team first.")

        app = bot.app()
        guilds = bot.guilds()
        guild_now = next((g for g in guilds if g["id"] == guild_id), None)
        problems = _bot_problems(
            app,
            guild_now,
            discord_api.MANAGER_PERMS,
            "The bot is no longer in that Discord server.",
        )
        if problems:
            raise BridgeError(" ".join(problems))
        if any(ch.casefold() == "ab-team" for ch in bot.channel_names(guild_id)):
            raise BridgeError(
                f"Server {guild['name']} already has an ab-team channel. "
                "If it is from an old team that nobody uses, delete the ab- channels in Discord first."
            )

        team_ch = bot.create_channel(guild_id, "ab-team", [mgr_id])
        team_key = team.new_key()
        state = {
            "v": 1,
            "team": team_name,
            "guild": guild_id,
            "manager": mgr_id,
            "token": token,
            "me": {"id": mgr_id, "name": mgr_name, "role": "Manager"},
            "personal": None,
            "channels": {"team": team_ch},
            "keys": {"team": [team_key]},
            "members": {mgr_id: {"name": mgr_name, "role": "Manager"}},
            "personals": {},
            "cursors": {},
            "listed": True,
            "inbox": [],
            "outbox": [],
            "skipped": 0,
            "synced_at": 0,
            "seen": [],
        }
        packed = team.pack(team_key, team_ch, mgr_id, team.member_list(state))
        state["outbox"].append([team_ch, packed])
        team.save(state)
        sync_failed = False
        try:
            team.sync(state)
        except discord_api.DiscordError:
            sync_failed = True

    cli_path = f'"{Path(__file__).resolve()}"'
    out(f"Team {team_name} is ready.")
    if sync_failed:
        out(
            "Could not reach Discord right now. The rest will be sent "
            "the next time Claude Code is open."
        )
    out(f"Next, invite someone by running: python3 {cli_path} invite")
    return 0


def _cmd_invite(
    ask: Callable[[str], str],
    ask_hidden: Callable[[str], str],
    out: Callable[[str], None],
) -> int:
    state = _require_manager(team.load())
    guild_id = state["guild"]
    mgr_bot = discord_api.Bot(state["token"], max_wait=60)

    raw_name = ask("Teammate's name: ")
    name = team.check_name(raw_name, "Name")
    name_slug = team.slug(name)
    if name_slug in _RESERVED_SLUGS:
        raise BridgeError(f'"{name}" cannot be used as a teammate name.')
    if name_slug in _all_role_slugs(state):
        raise BridgeError(f'"{name}" is already a role name.')

    roles = _existing_roles(state)
    if roles:
        out(f"Existing roles: {', '.join(roles.values())}")
    else:
        out("No roles yet. The role you type will create a new role channel.")

    typed_role = team.check_name(ask("Role: "), "Role")
    role_slug = team.slug(typed_role)
    _check_invite_state(state, name, typed_role, role_slug, mem_id=None)

    is_new_role = role_slug not in state["channels"]
    if is_new_role:
        ans = ask(f'Role "{typed_role}" is new. Create a new channel for it? (yes/no): ')
        if ans.strip().lower() not in ("y", "yes"):
            out("Stopped. Nothing was changed.")
            return 1

    mem_token, mem_bot, mem_me = _ask_token("Teammate's bot token: ", ask_hidden, out)
    mem_id = str(mem_me["id"])
    _check_invite_state(state, name, typed_role, role_slug, mem_id=mem_id)

    if not mgr_bot.in_guild(guild_id, mem_id):
        out("Add this bot to your Discord server using this link:")
        out(discord_api.install_url(mem_id, guild_id))
        ask("Press Enter once the bot is added: ")
        if not mgr_bot.in_guild(guild_id, mem_id):
            raise BridgeError("The bot is still not in the Discord server. Add it using the link and try again.")

    mem_app = mem_bot.app()
    mem_guild = next((g for g in mem_bot.guilds() if g["id"] == guild_id), None)
    problems = _bot_problems(
        mem_app,
        mem_guild,
        discord_api.MEMBER_PERMS,
        "The bot is not in this Discord server.",
    )
    if problems:
        raise BridgeError(" ".join(problems))

    with team.team_lock():
        state = _require_manager(team.load())
        resolved_name, resolved_role, reissue = _check_invite_state(
            state, name, typed_role, role_slug, mem_id=mem_id
        )
        if not mgr_bot.in_guild(state["guild"], mem_id):
            raise BridgeError("The bot is not in the Discord server.")

        mgr_id = state["manager"]
        team_ch = state["channels"]["team"]

        if role_slug not in state["channels"]:
            role_ch = mgr_bot.create_channel(state["guild"], f"ab-{role_slug}", [mgr_id, mem_id])
            state["channels"][role_slug] = role_ch
            state["keys"][role_slug] = [team.new_key()]
            team.save(state)
        else:
            role_ch = state["channels"][role_slug]
            mgr_bot.allow(role_ch, mem_id)

        mgr_bot.allow(team_ch, mem_id)

        if reissue:
            personal_key = state["personals"][mem_id]
        else:
            personal_key = team.new_key()
            state["personals"][mem_id] = personal_key
        state["members"][mem_id] = {"name": resolved_name, "role": resolved_role}

        packed = team.pack(state["keys"]["team"][0], team_ch, mgr_id, team.member_list(state))
        state["outbox"].append([team_ch, packed])
        team.save(state)

        code = team.make_code(
            {
                "t": mem_token,
                "g": state["guild"],
                "b": mem_id,
                "m": mgr_id,
                "T": state["team"],
                "n": resolved_name,
                "r": resolved_role,
                "c": {"team": team_ch, role_slug: role_ch},
                "k": {
                    "team": list(state["keys"]["team"]),
                    role_slug: list(state["keys"][role_slug]),
                },
                "p": personal_key,
            }
        )

        sync_failed = False
        try:
            team.sync(state)
        except discord_api.DiscordError:
            sync_failed = True

    out(
        f"Send this privately. Anyone with this code can join as {resolved_name}. "
        "Delete the message after they join."
    )
    out(code)
    if sync_failed:
        out(
            "Could not reach Discord right now. The member list will be sent "
            "the next time the manager's Claude Code is open."
        )
    return 0


def _cmd_remove(ask: Callable[[str], str], out: Callable[[str], None]) -> int:
    state = _require_manager(team.load())
    cleaned = team.check_name(ask("Teammate to remove: "), "Name")
    target_slug = team.slug(cleaned)
    found = _find_member_by_slug(state, target_slug)
    if found is None:
        raise BridgeError(f'No teammate named "{cleaned}" was found.')
    target_id, target_info = found
    if target_id == state["manager"]:
        raise BridgeError("The manager cannot be removed.")
    target_name = target_info["name"]

    out(f"{target_name} keeps whatever is already on their laptop. This cannot be undone.")
    confirm = ask(f"Type {target_name} again to confirm: ")
    if unicodedata.normalize("NFC", confirm.strip()) != target_name:
        out("Name did not match. Nothing was changed.")
        return 1

    with team.team_lock():
        state = _require_manager(team.load())
        found_now = _find_member_by_slug(state, target_slug)
        if found_now is None:
            raise BridgeError(f'No teammate named "{cleaned}" was found.')
        target_id, target_info = found_now
        if target_id == state["manager"]:
            raise BridgeError("The manager cannot be removed.")

        target_name = target_info["name"]
        target_role_slug = team.slug(target_info["role"])
        mgr_id = state["manager"]
        mgr_bot = discord_api.Bot(state["token"], max_wait=60)
        team_ch = state["channels"]["team"]
        role_ch = state["channels"].get(target_role_slug)

        try:
            mgr_bot.disallow(team_ch, target_id)
            if role_ch and role_ch != team_ch:
                mgr_bot.disallow(role_ch, target_id)
        except discord_api.DiscordError as e:
            raise BridgeError(
                f"Could not close all of {target_name}'s access in Discord ({e}) "
                f"{target_name} is still in the team, but some access may already be closed. Run remove again to finish."
            ) from None

        kick_failed = False
        try:
            mgr_bot.kick(state["guild"], target_id)
        except discord_api.DiscordError:
            kick_failed = True

        state["members"].pop(target_id, None)
        state["personals"].pop(target_id, None)
        new_team_key = team.new_key()
        state["keys"]["team"].insert(0, new_team_key)
        new_role_key: str | None = None
        if target_role_slug in state["keys"]:
            new_role_key = team.new_key()
            state["keys"][target_role_slug].insert(0, new_role_key)

        for bid, info in state["members"].items():
            if bid == mgr_id:
                continue
            keys_for_member = {"team": new_team_key}
            if new_role_key is not None and team.slug(info["role"]) == target_role_slug:
                keys_for_member[target_role_slug] = new_role_key
            personal = state["personals"][bid]
            state["outbox"].append(
                [team_ch, team.pack_keys(personal, team_ch, mgr_id, bid, keys_for_member)]
            )

        state["outbox"].append(
            [team_ch, team.pack(new_team_key, team_ch, mgr_id, team.member_list(state))]
        )
        team.save(state)

        sync_failed = False
        try:
            team.sync(state)
        except discord_api.DiscordError:
            sync_failed = True

    if kick_failed:
        out(
            f"Discord did not remove {target_name}'s bot from the server. "
            "Their access is closed, but please also remove the bot in Discord: Server Settings > Members."
        )
    out(f"{target_name} was removed from {state['team']}.")
    if sync_failed:
        out(
            "Could not reach Discord right now. The removal will finish by itself "
            "the next time the manager's Claude Code is open."
        )
    return 0


def _leave_damaged(ask: Callable[[str], str], out: Callable[[str], None]) -> int:
    p = team.team_path()
    out(f"The team file on this laptop is damaged: {p}")
    out("If you are the manager and have a backup, stop here and put the backup back.")
    confirm = ask("Type leave to move the damaged file away: ")
    if confirm.strip() != "leave":
        out("Nothing was changed.")
        return 1

    with team.team_lock():
        try:
            team.load()
        except BridgeError:
            pass
        else:
            raise BridgeError("The team file changed while waiting. Nothing was changed.")
        p = team.team_path()
        dst = p.with_name(f"team.damaged-{int(time.time())}.json")
        replace(p, dst)

    out(f"Moved the damaged file to {dst}.")
    return 0


def _cmd_leave(ask: Callable[[str], str], out: Callable[[str], None]) -> int:
    try:
        state = team.load()
    except BridgeError:
        return _leave_damaged(ask, out)
    if state is None:
        raise BridgeError("This laptop is not in a team.")
    team_name = state["team"]
    is_manager = state["me"]["id"] == state["manager"]

    if is_manager:
        out("You hold the only copy of the team's keys. Nobody can be invited or removed after this.")
    confirm = ask(f"Type the team name ({team_name}) to leave: ")
    if unicodedata.normalize("NFC", confirm.strip()) != team_name:
        out("Team name did not match. Nothing was changed.")
        return 1

    with team.team_lock():
        state = team.load()
        if state is None:
            raise BridgeError("This laptop is not in a team.")
        if state["team"] != team_name:
            raise BridgeError("The team changed while waiting. Nothing was changed.")
        p = team.team_path()
        p.unlink(missing_ok=True)
        try:
            p.parent.rmdir()
        except OSError:
            pass

    out(f"Left team {team_name}.")
    return 0


def main(
    argv: list[str],
    ask: Callable[[str], str] = input,
    ask_hidden: Callable[[str], str] = getpass.getpass,
    out: Callable[[str], None] = print,
) -> int:
    """Run a team CLI command (create, invite, remove, leave)."""
    if len(argv) != 1 or argv[0] not in ("create", "invite", "remove", "leave"):
        out(_USAGE)
        return 2

    cmd = argv[0]
    try:
        if cmd == "create":
            return _cmd_create(ask, ask_hidden, out)
        if cmd == "invite":
            return _cmd_invite(ask, ask_hidden, out)
        if cmd == "remove":
            return _cmd_remove(ask, out)
        return _cmd_leave(ask, out)
    except (KeyboardInterrupt, EOFError):
        out("Stopped.")
        return 1
    except BridgeError as e:
        msg = " ".join(str(e).splitlines()).strip()
        out(msg)
        return 1


if __name__ == "__main__":
    utf8_stdio()
    raise SystemExit(main(sys.argv[1:]))
