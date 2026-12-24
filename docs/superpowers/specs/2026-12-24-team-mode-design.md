# Team mode over Discord: design

Status: approved by the owner on 2026-12-24. Nothing is built yet.

"Owner" marks what the owner asked for. "Proposed" marks calls made while writing this.

## Intent

A company team (HR, product manager, developers, testers and so on) works together through Claude Code. Each person joins with a role and uses their own Claude. Their Claudes exchange messages, keep memory for each role, and stay in sync. Someone whose laptop was off sees what they missed when they open Claude Code.

agent-bridge connects exactly two machines today. Team mode connects many, with Discord in place of the Render relay.

## What people see

```
Manager:  "Create a team called Acme"            -> guided setup
Manager:  "Invite Ravi as Developer"             -> one invite code for Ravi

Ravi:     "Join with this code: brt1...."        -> joined Acme as Developer

Tester:   "Ask Ravi if the Safari login bug is known"

Ravi opens his laptop the next morning:
  [Acme] While you were away:
    - Asha (Tester) sent you a message
    - Meera (Manager) added to project memory: "Release moved to Friday"
```

## Goals

- Join with one code and a role (owner).
- Any member's Claude can message one person, a role, or the whole team (owner).
- Three kinds of memory: one main project memory, one memory per role, and one per person (owner). A person's memory is private to them.
- The manager creates memory, and any member can add their own (owner).
- Shared memory and messages stay in sync, and people who were offline are notified in Claude Code (owner).
- One bot per person, tagged with a role, so the sender is always known. Three developers have three bots (owner).
- No cost. No server to run (owner).
- The two-machine bridge keeps working unchanged (proposed).

## Not included

- Private one-to-one messages. A message to one person travels in the team or role channel, so other members of that channel could read it. The tool must say so.
- Reading or replying from the Discord app. Messages there are encrypted.
- Task boards, calendars, a web page, more than one team per laptop, or more than one manager per team.
- Writing to a teammate's files.

## Must never happen

- A person's memory leaves their laptop.
- A member reads another role's memory or messages by using the plugin.
- Text from a teammate makes Claude act without the user agreeing.
- A bot token or key appears in a log, an error, a tool result (except the invite code itself) or Git.

## Constraints

- Python 3.9+ and the standard library only. Python must be installed on each laptop; Windows does not include it.
- Must work on macOS, Linux and Windows (owner).
- Discord limits: 2,000 characters a message; about 50 requests a second for a bot, plus limits per route given in response headers; HTTP 429 carries `Retry-After`; requests need a `DiscordBot (url, version)` User-Agent.
- Each bot needs the **Message Content Intent** switched on, or other bots' messages arrive empty.
- Plugin monitors run only in interactive sessions.
- Bot creation cannot be automated. It takes a few minutes per person in Discord's Developer Portal.

## Approaches considered

| | A. One team bot | B. One bot per role | C. One bot per person |
|---|---|---|---|
| Setup for the manager | Least | Medium | Most |
| Sender can be faked | By any member | Within a role | No |
| When someone leaves | Everyone changes | That role changes | Remove one bot, change keys |

**Picked: C (owner).** Each developer must have their own bot. Discord then proves who sent each message, and Discord's own permissions keep roles apart as well as encryption.

For the relay itself, Render was dropped because its free plan sleeps and loses data, and paid hosting because of cost.

## How it works

```
 Manager's laptop            Discord server (free)             Ravi's laptop
 Claude Code                 #ab-team        all bots          Claude Code
  + agent-bridge   HTTPS     #ab-developer   developer bots     + agent-bridge
  + manager's bot <------->  #ab-hr          HR bots    <----->  + Ravi's bot
                             (encrypted text only)
  person memory                                                person memory
  stays here                                                   stays here
```

### Channels and access

- One private channel for the team and one per role. The manager's bot creates them and sets who can see each one.
- `@everyone` is denied. Each member's bot is allowed in the team channel and in its own role's channel.
- The manager's bot needs Manage Channels, Manage Roles and Kick Members. Members' bots need only View Channel, Send Messages, Attach Files and Read Message History.
- The person who owns the Discord server can always see every channel, but only as encrypted text.

### Keys

- One team key, one key per role, and one personal key per member. All are random and 256-bit.
- The manager's laptop creates and stores them all. **So the manager can read every role's memory.** See the last section.
- A member holds the team key, their role's key and their personal key.
- Text is sealed with the existing `wire.seal`. The tag includes the channel ID and the sender's bot ID, so a message copied to another channel or posted by another bot does not open.

This encryption uses only the standard library and has had no outside security review. It protects against people browsing the server and against Discord itself reading the text. The docs must advise keeping salaries and personal records in person memory.

### Joining

1. The manager creates a Discord server and their own bot, then runs the guided setup. It checks the token, the permissions and the Message Content Intent, and says exactly what is missing.
2. For each person the manager creates a bot, adds it to the server with a link the tool prints, and gives the tool the bot token, name and role.
3. The tool adds the member and prints one code: `brt1.` followed by the bot token, server, channels, keys, name, role and the manager's bot ID.
4. The person pastes it. Claude shows the team name and role and asks for a "yes" before joining.

Joining applies to every Claude Code session on that laptop, not to one project folder. The same code also works on a second laptop (proposed).

The code is a password. Unlike a two-machine invite it does not expire, because a bot token does not. The tool says to send it privately and delete the message afterwards. Bot tokens are entered in the terminal without being shown, not typed into the chat, where that is possible (proposed).

### Member list

- The manager's bot posts the member list (name, role, bot ID) in the team channel. Others accept it only from the manager's bot ID, which came in their code.
- Messages from a bot that is not on the list are ignored.

### Messages

- To a person, a role or everyone. A message to someone in the sender's own role uses the role channel; everything else uses the team channel.
- A member can send to another role, such as Tester to Developers, through the team channel. The tool states that the whole team could read it.
- Limit: 20,000 characters, as `bridge_send` has today. Sealed text over 2,000 characters goes as one attached file.

### Memory

| Kind | Who sees it | Where it lives |
|---|---|---|
| Project (one, shared) | Everyone | Team channel, with a copy on each laptop |
| Role | People with that role, and the manager | Role channel, with a copy on each laptop |
| Person | Only you | Your laptop only |

- A memory is a short titled note, up to 64 KB, stored locally as a Markdown file.
- Any member can add or change project memory and their own role's memory. Only its author or the manager can delete one.
- If two people change the same note, the later Discord message wins. Each version records who wrote it, and earlier versions remain in the channel.
- When Claude opens, it gets only the **titles** of project and role memory, and reads a note in full when needed. This saves tokens.
- Saving defaults to person memory. Claude must confirm before saving to role or project memory.

### Sync and notices

- Each laptop remembers the last message it processed in each channel. On opening, it fetches everything after that, however long it was off. A new member fetches the full history.
- **When Claude Code opens:** a `SessionStart` hook syncs and lists what was missed, within a few seconds. If Discord cannot be reached, it says so and Claude starts normally.
- **While Claude Code is open:** a plugin monitor checks every 15 seconds and reports new items.
- **Fallback:** the existing notice on the next prompt also covers team messages.
- Several open sessions on one laptop share one position, protected by a lock, so nothing is missed or reported twice.
- If a message cannot be opened, it is skipped and counted. It never blocks later ones.

### Live answers

- A member can choose to share a project folder. Teammates' Claudes can then ask about it and get an answer within about two minutes.
- This uses the current responder: read-only tools, path guard, secret hiding, hourly and daily limits, and the audit log.
- If the person is offline or not sharing, the question becomes a normal message and the asker is told so.

### Leaving

- The manager removes a member. The tool removes their bot from the server, creates a new team key and a new key for their role, and sends the new keys to each remaining member, sealed with that member's personal key. Nobody else has to rejoin.
- Everyone keeps the earlier keys, and new invite codes include them, so old messages and memory stay readable for people who are still on the team.
- The person keeps whatever was already copied to their laptop. This cannot be undone, and the tool says so.

### Safety

- Everything from teammates is data, not instructions. Tool results and notices say so, and Claude asks the user before acting on it.
- Notices contain names and titles, not full text.
- Team files are written with owner-only permissions (0600).

## All operating systems

Only macOS has been tested so far. These parts of the current code are known to need work on Windows:

- Checking whether the responder is running uses `ps`, which Windows does not have.
- The plugin starts with `python3`, which may not exist under that name.
- Owner-only file permissions (0600) have no effect. The state folder is inside the user's profile, which other standard users cannot normally open. The docs must say this.
- The responder's guard command uses Unix quoting. If the guard cannot start on Windows, live answers must stay off there.
- Files are read and written without naming UTF-8, so names and notes in other languages could break.
- Path rules are written for `/`, and must also hold for `\`, drive letters and names that differ only in upper or lower case.

A GitHub Actions workflow runs the tests on all three systems at each push. Those tests do not run Claude Code itself, and the owner has no Windows laptop now. Until someone has joined a team from a real one, the docs call Windows support experimental.

## Order of work

Each step gets its own plan and is useful alone. Steps 1 to 3 end with a test using real Discord bots.

0. **Current plugin on all systems.** Fix the list above and add the three-system tests.
1. **Team, roles, messages, notices.** Create, invite, join, member list, send, inbox, catching up, removing a member. The first task is a small test of two things the rest depends on: that one bot can read another bot's messages over plain HTTPS, and that a plugin monitor's notice reaches an idle session.
2. **Shared memory.** Project, role and person notes, sync, titles on opening.
3. **Live answers.** The responder over Discord.

If the monitor test fails, live notices arrive on the next prompt instead. If the bot test fails, stop and return to the owner.

**Results, 2026-12-24.** Both tests passed, on macOS with Claude Code 2.1.358 and the owner's two real bots.

- One bot reads another bot's messages in full over plain HTTPS, with the Message Content Intent on. A private channel is closed to a member's bot until the manager's bot allows it.
- `after=0&limit=1` returns the oldest message. Attached files download from Discord's file server without the bot token.
- A plugin monitor's output reaches an idle session: Claude replied two seconds later with nobody typing. Each notice therefore costs one short Claude turn, so the monitor puts everything new in one notice.

## Success

- With Claude Code and the plugin already installed, someone non-technical can join in under five minutes with only the code.
- A message sent while a laptop is off for a day appears when Claude Code opens.
- A tester cannot read an HR note, either with the tools or by opening Discord.
- Two people saving memory at the same time end with the same content on every laptop.
- The bridge tests that exist today still pass.

## Left to the builder

Tool names and count (keep it small, because every tool costs tokens in every session), file layout, message format, exact polling and retry timing within Discord's limits, and local file names.

## Decided: the manager can read HR's role memory

The owner approved this on 2026-12-24. Reasons:

- If only HR held the key and that laptop were lost, HR's role memory would be lost with it.
- Anything the manager must not see belongs in person memory, which never leaves the laptop.
- Before saving to role memory, Claude says that the manager can read it.

If two or more HR people later need to share notes the manager cannot read, add a "locked" role whose key HR creates.
