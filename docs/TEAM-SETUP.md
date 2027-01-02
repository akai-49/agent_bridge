# Team setup guide (for managers)

> **Preview:** team mode passes its automated tests, but nobody has used it on a real Discord server yet. It is optional: everything else in the plugin works without Discord.

Use this guide to set up encrypted team messaging in Claude Code over a free Discord server.
There is no server to run and no cost.

## 1. What you get

When you open Claude Code, it checks for missed messages from your team and shows a short notice like this:

```text
[Acme] While you were away:
  - Asha (Tester) sent you a message
  - Ravi (Developer) sent everyone 2 messages
```

- Notices show only who wrote, their role, who it was sent to, and how many messages arrived. They never show message text until you ask Claude to read your inbox.
- While Claude Code is open, it checks for new messages every 15 seconds.
- Messages from teammates are always marked as data, not instructions.

## 2. Before you start

Each person on the team needs:

1. **Claude Code** installed and signed in, with the **agent-bridge** plugin installed.
   Run these two commands in a terminal, then restart Claude Code:
   ```bash
   claude plugin marketplace add AgencyBee/agent_bridge
   claude plugin install agent-bridge@agent-bridge
   ```
2. **Python 3** (`python3 --version` must work in Terminal; Python 3.9 or newer).
   On Windows, see the [Windows support](../README.md#windows-support) section in `README.md` first.
3. **A free Discord account** (for the manager, to create the server and bots; teammates do not even need their own Discord account).

## 3. Make the Discord server

1. Open Discord (the app or `https://discord.com/app`).
2. Click the **+** button (**Add a Server**) in the left sidebar.
3. Choose **Create My Own**.
4. Choose **For me and my friends**.
5. Give the server a name (for example, your team name) and click **Create**.
6. Do **not** create any channels. The plugin creates private channels for you automatically.

## 4. Make the manager's bot

1. Open the [Discord Developer Portal](https://discord.com/developers/applications) and sign in.
2. Click **New Application**, enter a name (for example, `Acme Manager`), accept the terms, and click **Create**.
3. In the left menu, open **Installation**:
   - Set **Install Link** to **None**.
   - Click **Save Changes**.
4. In the left menu, open **Bot**:
   - Turn **Public Bot** **off**.
   - Scroll down and turn **Message Content Intent** **on**.
   - Click **Save Changes**.
   - Click **Reset Token**, confirm, and copy the token right away into a password manager. Discord shows this token only once.
5. In the left menu, open **OAuth2** > **URL Generator**:
   - Under **Scopes**, tick **bot**.
   - Under **Bot Permissions**, tick these 7 boxes:
     1. **View Channels**
     2. **Send Messages**
     3. **Attach Files**
     4. **Read Message History**
     5. **Manage Channels**
     6. **Manage Roles**
     7. **Kick Members**
   - Make sure **Integration Type** is **Guild Install**.
6. Copy the **Generated URL** at the bottom, open it in your browser, choose your new Discord server, and approve it.

> **Important:** Add the manager's bot to your server **first**, before any teammate bot. Discord only lets a bot remove bots that were added after it.

## 5. Create the team

1. Open Claude Code and ask:
   `"show my team status"`
2. Because you are not in a team yet, Claude shows the exact terminal command to create one. It looks like:
   ```bash
   python3 "/path/to/server/team_cli.py" create
   ```
3. Open **Terminal** (not Claude Code) and run that command.
4. When it asks for **Manager bot token**, paste the token from your password manager and press **Enter**.
   Nothing shows on screen while you paste. That is normal.
5. Enter your **Team name** (1 to 40 characters, with at least one letter).
6. Enter **Your name** (do not use `team`, `everyone`, or `manager`).
7. When it finishes, it prints `Team <name> is ready.` and gives you the exact `invite` command to run next.

## 6. Invite someone

Make one bot for each teammate so you can revoke one person later without affecting anyone else.

1. In the [Discord Developer Portal](https://discord.com/developers/applications), create a bot for that person the same way:
   - Click **New Application** and name it (for example, `Acme Ravi`).
   - Open **Installation**: set **Install Link** to **None**, and save.
   - Open **Bot**: turn **Public Bot** **off**, turn **Message Content Intent** **on**, and save.
   - Click **Reset Token** and copy the token (you will paste it in a moment).
   - You can skip **OAuth2 > URL Generator** for teammate bots. The `invite` command prints the install link for you. (If you prefer to set permissions yourself in OAuth2, tick only the first 4 permissions: **View Channels**, **Send Messages**, **Attach Files**, **Read Message History**.)
2. In **Terminal**, run the `invite` command shown by `create` (or ask Claude `"show my team status"` to see it again):
   ```bash
   python3 "/path/to/server/team_cli.py" invite
   ```
3. Enter the **Teammate's name** and their **Role** (for example, `Developer` or `Tester`).
   If the role is new, answer `yes` to create a private channel for it.
4. Paste the **Teammate's bot token** when asked (nothing shows while pasting) and press **Enter**.
5. If the bot is not in your Discord server yet, the command prints a link (`https://discord.com/oauth2/authorize?...`).
   Open that link in your browser, add the bot to your server, then return to Terminal and press **Enter**.
6. The command prints an invite code starting with `brt1.`.
   Send that code to your teammate in a private message, and delete the message after they join.

## 7. Join (for the teammate)

1. Open Claude Code in any folder.
2. Tell Claude:
   `"join my team with this code: brt1...."`
3. Claude shows the team name, your name, and your role, and asks you to confirm.
4. Check that the team name and role are right, then answer **yes**.
5. Claude replies `Joined team <team> as <name> (<role>).`

## 8. Use it

Talk to Claude in plain English:

- **Send to one person:** `"send Ravi a team message: the login fix is ready to test"`
- **Send to a role:** `"send a team message to Developer: please pull main before noon"`
- **Send to everyone:** `"send a team message to everyone: deploy starts at 4pm"`
- **Read messages:** `"read my team inbox"`
- **Check team status and commands:** `"show my team status"`

Messages can be up to 20,000 characters long. If Discord is offline when you send, the message is saved and sent automatically when the connection returns.

## 9. Who can read what

| What you send | Who can read it |
|---|---|
| Message to **everyone** | Everyone in the team (including the manager) |
| Message to a **role** (from someone in that role, or from the manager) | Everyone in that role and the manager |
| Message to **one person** | People in that person's role channel (the other members of that role and the manager, if you share that role or you are the manager); otherwise everyone in the team |

- **The manager can read every role's messages.**
- **Cross-role messages:** A member's message to a role that is not their own (or to a person in another role, or to the manager) goes through the main team channel, where everyone's laptop in the team could open it. Claude always tells you after sending who else could read it.
- **The Discord server owner sees only encrypted text.** Channels in Discord hold sealed strings (`ab1....`, `ab1k....`, or `ab1f` attachments), not plain messages.

## 10. Remove someone; leave the team

### Remove someone (manager only)

1. Ask Claude `"show my team status"` to get your exact `remove` command, then run it in **Terminal**:
   ```bash
   python3 "/path/to/server/team_cli.py" remove
   ```
2. Type the teammate's name, then type their exact name again to confirm.
3. The command removes their bot's access in Discord, tries to remove their bot from the server, and gives everyone else fresh encryption keys automatically.
   - They keep whatever messages were already saved on their laptop, and cannot read any new ones.
   - If Discord does not let your bot kick theirs (for example, if their bot was added before yours), remove their bot manually in Discord under **Server Settings > Members**.

### Leave the team (anyone)

1. Ask Claude `"show my team status"` to get your exact `leave` command, then run it in **Terminal**:
   ```bash
   python3 "/path/to/server/team_cli.py" leave
   ```
2. Type the team name to confirm. This deletes `~/.claude-bridge/team/team.json` on your laptop.
   *(If the manager leaves, nobody can be invited or removed afterward unless you restore a backup of that file.)*

## 11. Keep it safe

- **The invite code is a password.** Anyone with a `brt1....` code can join as that person and read their messages. Send it privately and delete it after they join.
- **What goes to Anthropic:** Pasting an invite code into Claude makes it part of that Claude conversation, which is sent to Anthropic like any other message. Messages you read or send through Claude are also part of that conversation.
- **Never paste bot tokens into Claude.** Bot tokens go only into the `create` and `invite` commands in Terminal.
- **No outside security review:** The encryption is built from standard parts, but it has had no outside security audit. Do not send salaries, passwords, or sensitive personal records.
- **Back up the manager's team file:** Keep a private backup of `~/.claude-bridge/team/team.json` (on Windows: `%USERPROFILE%\.claude-bridge\team\team.json`). Without it, nobody can be invited or removed. Make a new backup after every invite or removal, because the keys change.

## 12. If something does not work

- **Message Content Intent is off:**
  If `create`, `invite`, or `team_join` says Message Content Intent is turned off, open the bot in the [Discord Developer Portal](https://discord.com/developers/applications) > **Bot**, turn **Message Content Intent** **on**, click **Save Changes**, and try again.
- **`"This invite code no longer works."`**
  The bot's token was reset, or the bot was removed from the Discord server or channels. Ask the manager for a new invite code.
- **`"The invite code is incomplete or not a team invite code."`**
  Part of the code is missing. Copy the whole `brt1....` line again.
- **`"Could not reach Discord"`**
  Check your internet connection. Messages you send while offline are saved and sent automatically when Discord is reachable again. When Claude opens offline, it still starts and shows any messages already saved on your laptop.
- **`"The team file on this laptop is damaged"`**
  Put a backup back; or run the `leave` command (it moves the damaged file away and deletes nothing) and ask the manager for a new invite code. A manager without a backup has to create a new team.
- **`"Your team does not know about you yet"`**
  Have the manager open Claude Code once, then try again.
- **`ab-team` already exists when creating a team:**
  If that channel is from an old team that nobody uses anymore, delete the `ab-` channels in Discord first and run `create` again.
- **Windows is experimental:**
  All automated tests run on macOS, Linux, and Windows, though nobody has tested team mode on a real Windows laptop yet. Make sure `python3 --version` works in a new terminal before starting (see `README.md`).
