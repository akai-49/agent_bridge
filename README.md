# Agent Bridge

<p align="center">
  <img src="docs-site/assets/agent-bridge-banner.svg" alt="Agent Bridge" width="100%">
</p>

<p align="center">
  <a href="https://agencybee.github.io/agent_bridge/"><strong>📚 Open the full documentation website</strong></a>
  ·
  <a href="https://agencybee.github.io/agent_bridge/guide.html">Setup guide</a>
  ·
  <a href="https://agencybee.github.io/agent_bridge/security.html">Security</a>
</p>

**Share project context between Claude Code sessions—locally across project folders or remotely across computers.**

Agent Bridge is a Claude Code plugin with three related capabilities:

- **Local folder sharing:** Claude sessions in separate project folders on the same computer can discover one another, exchange messages, and access files under explicit grants.
- **Cross-machine Q&A:** Two Claude Code installations can pair through an HTTPS relay. Either side can ask questions about the other side's repository; the remote side answers with a detached Claude Code process restricted to read-only repository tools.
- **Teams over Discord (preview, optional):** Teammates send each other encrypted messages from Claude Code, to a person, a role or everyone, through a free Discord server.

Agent Bridge is not a standalone chatbot, a general-purpose remote desktop, or an Ollama integration. Its AI workflows use **Claude Code**. Python runs the plugin's local MCP server and responder; the relay itself uses Python's standard library.

> **Important:** Read the security notes before sharing a project. The responder is designed for read-only inspection, but automated secret redaction is not a guarantee that secrets embedded in source files can never be disclosed.

## Documentation website

A step-by-step documentation portal is available at **[agencybee.github.io/agent_bridge](https://agencybee.github.io/agent_bridge/)**. It includes installation, local sharing, two-machine pairing, Windows setup, relay deployment, security, configuration, operational limits and troubleshooting.

## Contents

- [How it works](#how-it-works)
- [Requirements](#requirements)
- [Install the plugin](#install-the-plugin)
- [Local folder sharing](#local-folder-sharing-same-computer)
- [Cross-machine Q&A](#cross-machine-qa)
- [Teams over Discord](#teams-over-discord)
- [Windows support](#windows-support)
- [Run your own relay](#run-your-own-relay)
- [Previews: dashboard and other AI models](#previews-dashboard-and-other-ai-models)
- [Security model and limitations](#security-model-and-limitations)
- [Operational limits](#operational-limits)
- [Troubleshooting](#troubleshooting)
- [Uninstall and cleanup](#uninstall-and-cleanup)
- [Development and tests](#development-and-tests)
- [Documentation](#documentation)

## How it works

### Local folder sharing

Each project folder that uses the plugin becomes a local peer. A session can grant another peer **read** or **write** access to its folder. Grants are explicit and can be revoked. Peers can list files, search file contents, read permitted files, write when granted, and exchange inbox messages.

Local sharing is for project folders on the **same computer**. It does not use the network relay.

### Cross-machine Q&A

Cross-machine mode uses three parts:

1. **Claude Code plugin on each computer** — exposes the bridge tools to the active Claude session.
2. **Relay** — authenticates pairing and routes encrypted questions and answers. It does not need the end-to-end key to read the message contents.
3. **Responder on the answering computer** — a detached Claude Code process that polls the relay and answers questions about its configured repository using restricted read-only tools.

Both sides make outbound HTTPS requests; the relay does not need an inbound connection to either developer's laptop.

### Architecture at a glance

```text
Local folder sharing (one computer)

Claude session A <---- explicit local grants ----> Claude session B
      |                                               |
  Project A                                       Project B


Cross-machine Q&A (two computers)

Computer A                                      Computer B
Claude Code                                     Claude Code
bridge tools                                    bridge tools
    |                                               |
    | HTTPS: encrypted question                    |
    v                                               v
    +-------------> HTTPS relay <------------------+
                        |
                   ciphertext queue
                        |
                        v
                 Read-only responder
                 claude -p (Sonnet)
                        |
                 repository inspection
                        |
    +<------------ encrypted answer ---------------+
    |
Claude session A
```

## Requirements

### All platforms

- Claude Code CLI installed and authenticated on each computer that will use the AI workflows.
- Python **3.9 or newer**, available as `python3` in a new terminal. The plugin uses Python's standard library; no pip packages are required for the plugin itself.
- Internet access for plugin installation and cross-machine relay use.

The repository's automated test workflow covers macOS, Linux, and Windows, including Python 3.9 and 3.14 on selected runners. CI tests do not replace a real two-computer test.

### Claude Code account and model usage

The responder launches Claude Code non-interactively with `claude -p` and selects `--model sonnet`. The machine answering questions must have a working Claude Code authentication method and sufficient usage allowance for these invocations.

Installing the plugin does **not** include Claude model access. A Claude subscription is not the only possible way to authenticate Claude Code, but an eligible Claude Code access method or API billing arrangement is required. Check the current Claude Code documentation and your account's terms for supported authentication and billing options.

The responder works only with Claude Code. The [adapters for other AI models](#previews-dashboard-and-other-ai-models) are a preview that no plugin tool uses yet.

## Install the plugin

The normal installation uses Claude Code's plugin marketplace. You do not need to clone this repository just to install or use the plugin.

1. Open a terminal.
2. Add the marketplace:

   ```bash
   claude plugin marketplace add AgencyBee/agent_bridge
   ```

3. Install the plugin:

   ```bash
   claude plugin install agent-bridge@agent-bridge
   ```

4. Restart Claude Code so it loads the plugin.
5. Start Claude Code **from the project folder** you intend to use:

   ```bash
   cd /path/to/your/project
   claude
   ```

6. In the Claude session, ask:

   ```text
   List your bridge tools.
   ```

   The plugin should expose the `bridge_*` tools, including local peer tools and network tools such as `bridge_invite`, `bridge_join`, `bridge_ask`, `bridge_status`, and `bridge_net_revoke`.

If the tools do not appear, check `claude plugin list`, confirm installation succeeded, restart Claude Code, and ensure the terminal's `python3 --version` command works.

### Update the plugin

Run:

```bash
claude plugin marketplace update agent-bridge
claude plugin update agent-bridge@agent-bridge
```

Then restart Claude Code. Compatibility information for older plugin versions is maintained below and in the release notes.

## Local folder sharing (same computer)

Use local sharing when two Claude Code sessions are working in different project folders on the **same machine**.

1. Open Claude Code from each project folder at least once.
2. In each session, ask Claude to identify the bridge peer:

   ```text
   bridge whoami
   ```

3. In the project whose files you want to share, grant the other peer access:

   ```text
   Grant read access to <peer-name>.
   ```

   Use a write grant only when you intentionally want that peer to modify files.

4. From the receiving project, try:

   ```text
   List files in <peer-name>.
   Grep for <pattern> in <peer-name>.
   Read notes.md from <peer-name>.
   Send <peer-name> a message.
   ```

5. Check incoming messages with:

   ```text
   Check my bridge inbox.
   ```

6. Revoke access when it is no longer needed:

   ```text
   Revoke <peer-name>'s access.
   ```

**Notes**

- A peer is registered after its own session has used a bridge tool. If it does not appear, run `bridge whoami` in that project's Claude session.
- Access is explicit and directional: granting access to your folder is not the same as receiving access to the peer's folder.
- Read is the default grant. Write access should be granted only when necessary.
- The local bridge uses state under `~/.claude-bridge` by default; `BRIDGE_HOME` can override the state directory.
- Local inbox messages are asynchronous: the other session sees them when it next runs a bridge call or receives a prompt.

## Cross-machine Q&A

Cross-machine mode pairs two computers through a relay. The examples below use:

- **Machine A (inviter/asker):** creates an invite and initially asks questions.
- **Machine B (joiner/responder):** joins the invite and starts answering questions about its repository.

The answering side must be started from the repository root it is intended to expose. Do not start Claude Code from your home directory or a parent folder containing unrelated projects.

### 1. Install on both computers

Install the plugin on A and B using the steps in [Install the plugin](#install-the-plugin). Confirm Python and Claude Code are available on each machine.

On Machine B, also confirm Claude Code is logged in and can run a prompt. The responder uses B's Claude Code installation, model access and usage allowance.

### 2. Create an invite on Machine A

Start Claude Code from Machine A's project folder and ask:

```text
Create a bridge invite and show me the token.
```

Claude calls `bridge_invite`. It returns a single-use token in this form:

```text
brg1.<base64url-relay>.<invite_id>.<join_secret>.<e2e_key>
```

Share this token with Machine B through a private channel. Treat it like a password: anyone who obtains an unused token may be able to join the invitation. It expires after 15 minutes and can be used only once.

### 3. Join on Machine B

Open a terminal in the **backend/project repository root** on B, then start Claude Code:

```bash
cd /path/to/backend-repository
claude
```

Give Claude the token:

```text
Join the bridge with this token: brg1....
```

Claude must display the relay host encoded in the token and obtain your explicit confirmation before joining. Verify that the relay host is the one you expect before confirming.

On successful join, B starts a detached responder process rooted at the current project folder. The responder does not depend on the interactive Claude prompt remaining open, but the computer and its responder process must remain available.

### 4. Ask a question from Machine A

In Claude Code on A, ask a question about B's repository:

```text
Ask the backend bridge: how does the login endpoint work and what does it return?
```

The responder on B inspects permitted repository files and returns an answer. The question and answer travel through the relay encrypted and authenticated with the pairing's end-to-end key.

Check the session from either side:

```text
bridge status
```

### 5. Enable questions in the other direction (optional)

By default, B answers questions from A. B can ask A questions only after A explicitly opts in to serving its project folder.

On A, in the project folder you intend to share, ask:

```text
Serve this folder to the bridge.
```

Claude should show the exact folder and explain that the peer's responder will be able to read files there. Confirm only if you are comfortable sharing that folder.

Then B can ask:

```text
Ask the frontend bridge: how is the user profile page structured?
```

Serving is opt-in and should be limited to a repository that does not contain secrets or unrelated private material.

### 6. Revoke a session

From either paired side, ask Claude:

```text
Revoke the bridge session.
```

This calls `bridge_net_revoke`, revokes the session at the relay, stops the local responder where possible, and removes local network state.

### Pairing behaviour and compatibility

- Pairings are per project folder.
- Re-pairing in the same folder replaces that folder's prior network session and responder.
- Different folders keep separate pairings.
- An invite cannot be joined from the same folder that created it.
- Versions **0.4.0, 0.3.2, 0.3.1, 0.3.0 and 0.2.0** can communicate with one another. Version **0.1.x** is not compatible with those versions.
- Updating from 0.3.x does not require a new pairing. Pairings created by 0.2.0 must be recreated.

## Teams over Discord

> **Preview:** team mode passes its automated tests, but nobody has used it on a real Discord server yet. It is optional: everything else in the plugin works without Discord.

Send encrypted team messages to a person, a role or everyone from Claude Code. It uses a free Discord server with one bot per person, so there is no relay or server of your own to run. Messages that arrive while your laptop is off are shown the next time you open Claude Code.

- Tools: `team_status`, `team_join`, `team_send` and `team_inbox`.
- Creating a team, inviting, removing and leaving are terminal commands in `server/team_cli.py`, so a teammate's message cannot trigger them.
- Setup guide: [docs/TEAM-SETUP.md](docs/TEAM-SETUP.md).

## Windows support

Windows support is implemented and covered by CI, but the project still labels it **experimental** because automated tests are not the same as a complete real-world two-laptop validation.

### 1. Install Python

Open a new PowerShell terminal and check:

```powershell
python3 --version
```

It must work before installing or using the plugin. If the command is not found, install the Python install manager from [python.org](https://www.python.org/downloads/). Accept the option to add its executable directory (commonly `%LocalAppData%\\Python\\bin`) to your `PATH`, then close and reopen PowerShell.

Check again:

```powershell
python3 --version
```

### 2. Install Claude Code

Use the **native Windows Claude Code installer**, not the npm-installed Windows launcher. The answering/serving side requires:

- `claude.exe` available on `PATH`.
- Claude Code version **2.1.295 or newer**.

The version requirement is important: on Windows the responder relies on a pre-tool hook that blocks access if its path guard cannot run. The `onFailure: block` behaviour requires this Claude Code version. The plugin refuses to start answering on Windows if it cannot verify the required executable and version.

Check the executable and version in PowerShell:

```powershell
Get-Command claude.exe
claude.exe --version
```

Run Claude Code and complete login before testing responder functionality.

### 3. Install and verify the plugin

Use the same marketplace commands shown above:

```powershell
claude plugin marketplace add AgencyBee/agent_bridge
claude plugin install agent-bridge@agent-bridge
```

Restart Claude Code, open it from the intended project folder, and ask it to list the bridge tools.

### 4. Windows state and security notes

- State is stored in `%USERPROFILE%\\.claude-bridge` by default (unless `BRIDGE_HOME` is set).
- On Windows, files in that directory rely on your Windows account's filesystem permissions; POSIX file mode `0600` is not the security boundary.
- Windows paths, junctions/symlinks, reserved device names and alternate data stream syntax receive additional checks in the path guard.
- The cross-machine responder is not supported with an npm-only `claude.cmd` launcher.

## Run your own relay

Most users can use the built-in relay. You only need to run your own if you want to control hosting, availability, network policy or persistence.

### Relay selection

The relay URL is selected in this order:

1. An explicit `relay_url` argument to `bridge_invite`.
2. The `BRIDGE_RELAY_URL` environment variable.
3. The built-in default: `https://agent-bridge-htg7.onrender.com`.

Relay URLs must use HTTPS, except loopback addresses (`localhost`, `127.0.0.1`, or `::1`) for local development.

If the relay requires a key, the client uses `BRIDGE_RELAY_KEY`. The key is sent only to the selected relay URL (from `BRIDGE_RELAY_URL` or an explicitly supplied URL when that environment variable is unset). Do not reuse relay keys or put them in source control.

### Option A: Run locally for development

From a clone of this repository, run:

```bash
python3 relay/relay.py --port 8080
```

The relay binds to loopback by default. Verify health locally:

```bash
curl http://127.0.0.1:8080/healthz
```

Expected response:

```text
ok
```

For local clients, configure:

```bash
export BRIDGE_RELAY_URL="http://127.0.0.1:8080"
```

Loopback HTTP is accepted for local development only. Do not expose a plain HTTP relay over an untrusted network.

### Option B: Expose a local relay through ngrok

Run the local relay in one terminal:

```bash
python3 relay/relay.py --port 8080
```

In a second terminal, start an HTTPS tunnel:

```bash
ngrok http 8080
```

Copy the HTTPS forwarding URL and set it on the client machines before launching Claude Code:

```bash
export BRIDGE_RELAY_URL="https://your-ngrok-host"
```

Keep both the relay and tunnel running. The generated ngrok URL may change after a restart; create a new invite and pair again when it changes. The tunnel URL is public, so never share pairing tokens publicly.

On Windows, use the equivalent PowerShell environment-variable syntax:

```powershell
$env:BRIDGE_RELAY_URL = "https://your-ngrok-host"
```

### Option C: Deploy with Render

The repository includes a `render.yaml` Blueprint for the relay.

1. Create a Render Web Service/Blueprint from your fork or repository.
2. Review the service settings and environment variables in `render.yaml`.
3. Deploy and copy the HTTPS service URL.
4. Configure clients with that URL before creating invites.

The supplied configuration uses the free plan, an open relay setting (`RELAY_OPEN=1`), and an SQLite database at `/tmp/relay.db`. Free Render instances can spin down when idle and their local filesystem is ephemeral. A restart can therefore erase pending invites and sessions; users must create a new invite and join again.

For persistent or production use, choose suitable persistent storage and hosting, and review the relay exposure and authentication settings. Do not assume the free Blueprint is a durable production deployment.

### Public/open relay settings

The relay can be run in open mode for a shared service. Open mode permits public access to the invite endpoint without a relay key unless a `RELAY_KEY` is also configured. It does **not** make pairing tokens public-safe.

| Environment variable | Default | Purpose |
|---|---:|---|
| `RELAY_OPEN` | off | Permit a public bind without `RELAY_KEY`. Can also be enabled with `--open`. |
| `RELAY_KEY` | unset | Optional key required by the relay for invite creation. |
| `RELAY_TRUST_PROXY` | `0` | Number of trusted proxies used when interpreting `X-Forwarded-For` for rate limiting. Set this only to match your actual proxy topology. |
| `RELAY_INVITES_PER_IP_HOUR` | `10` | Invite requests per client IP per hour. |
| `RELAY_JOIN_FAILS_PER_IP_HOUR` | `30` | Failed join attempts per IP per hour. |
| `RELAY_MAX_PENDING_INVITES` | `1000` | Maximum pending invitations. |
| `RELAY_MAX_SESSIONS` | `500` | Maximum active sessions. |
| `RELAY_SESSION_TTL_HOURS` | `8` | Session lifetime in hours; values below 1 fall back to 8. |
| `RELAY_DB` | `relay.db` | SQLite database path. Use persistent storage if pairings must survive restarts. |

Set `BRIDGE_RELAY_KEY` on clients only when the chosen relay is configured with `RELAY_KEY`.

## Previews: dashboard and other AI models

Both run from a clone of this repository and need only Python's standard library.

- **Local dashboard:** run `python3 -m server.dashboard` and open <http://127.0.0.1:8765> to see registered peers, grant counts and unread local messages. It is read-only, answers only on this computer, and does not show project paths, credentials or message text. See [dashboard/README.md](dashboard/README.md).
- **Other AI models:** `server/providers.py` can send text to Gemini, Claude, Grok, Ollama or DeepSeek. No plugin tool uses it yet, and it does not replace the Claude Code responder. See [docs/MULTI_LLM_PROVIDERS.md](docs/MULTI_LLM_PROVIDERS.md).

## Security model and limitations

Security controls are enforced at multiple layers, but no single control makes arbitrary source repositories safe to expose.

### Pairing and transport

- Invite tokens are single-use and expire after 15 minutes.
- The relay authenticates the join and issues separate session credentials for the two peers.
- Questions and answers are sealed and authenticated using an end-to-end key carried in the invite token.
- The relay stores/routs ciphertext and metadata such as client IPs, timing and payload sizes; it does not possess the end-to-end key.
- HTTP redirects from the relay are refused so bearer credentials are not forwarded to a different host.
- Use a private channel for invite tokens. Revoke pairings as soon as they are no longer needed.

The implementation uses a custom HMAC-SHA256 counter-mode keystream construction (a nonce-based HMAC-SHA256 pseudorandom keystream XORed with the plaintext), with separate derived encryption and MAC keys and encrypt-then-MAC authentication. **It is not AES-CTR.** This is a custom cryptographic construction, not a claim of independent cryptographic audit or formal security review; deployments with high-security requirements should obtain expert review before relying on it.

### Read-only responder

The remote responder runs Claude Code in print mode (`claude -p`) with:

- The `Read`, `Grep`, and `Glob` tools allowed.
- Bash, Edit, Write, WebFetch, WebSearch and other unneeded tools disallowed.
- User settings and MCP servers excluded from the responder process.
- A maximum of eight model turns per question.
- A pre-tool hook that checks every Read/Grep/Glob request against the repository boundary.
- An execution timeout and local question budgets.

The path guard blocks traversal, paths outside the configured repository, escaping symlinks, hidden/dotfile paths, sensitive path patterns and non-allowlisted file extensions. Additional checks address Windows-specific path forms and reserved device names.

This is **read-only repository inspection**, not a sandbox for arbitrary code execution. The responder does not need Bash or file-writing tools.

### Secret redaction and repository hygiene

The responder attempts to redact common credential formats, including private-key blocks, cloud/API tokens, bearer tokens, URL passwords and secret-style configuration assignments. The relay and responder also apply request-size, rate and lifetime limits.

**Redaction is best-effort only.** A credential hardcoded in a source file may be paraphrased or otherwise disclosed by a model even when known token patterns are filtered. Before sharing a repository:

- Remove secrets from tracked files and rotate any credentials that were committed.
- Use environment variables or a proper secret manager for credentials.
- Review the exact repository folder being served.
- Do not expose home directories, parent folders containing unrelated projects, or repositories you are not authorized to share.
- Share pairing tokens privately and revoke sessions promptly.

### Audit logs and local state

Requests, questions, answers and rejections are logged locally to:

```text
~/.claude-bridge/audit.jsonl
```

The default state directory is `~/.claude-bridge`; set `BRIDGE_HOME` to use another location. Protect this directory because it contains bridge state and audit information. On Windows, access is protected by the Windows account and filesystem ACLs rather than POSIX mode bits.

### What the relay operator can see

The relay operator can observe connection metadata (including client IP addresses, request timing and sizes) and encrypted payloads. The operator cannot decrypt question and answer contents from the relay database alone if the end-to-end key has remained private.

## Operational limits

The current implementation enforces these limits:

| Limit | Value |
|---|---:|
| Maximum plaintext question size | 4096 bytes |
| Simultaneous unanswered questions | 1 per asker per session |
| Relay question rate | 20 per hour per asker per session |
| Responder local budget | 30 per hour and 200 per day |
| Responder execution timeout | 120 seconds |
| Ask-side result wait | Up to 130 seconds |
| Invite token lifetime | 15 minutes |
| Default relay session lifetime | 8 hours |
| Maximum relay request body | 256 KiB |
| Maximum pending invites (default) | 1000 |
| Maximum sessions (default) | 500 |

A second question sent while the first remains unanswered can return HTTP `409`. An unanswered question expires after 130 seconds. Rate-limit responses use HTTP `429`; oversized requests are rejected.

## Troubleshooting

| Symptom | What to check |
|---|---|
| No `bridge_*` tools appear | Run `claude plugin list`; confirm marketplace and plugin installation; restart Claude Code; verify `python3 --version` in a new terminal. |
| Plugin starts but Python is not found | Ensure `python3` is on `PATH`. On Windows, install the Python install manager and reopen PowerShell after updating `PATH`. |
| `bridge_join` refuses on Windows | Confirm you use the native `claude.exe` installer and version 2.1.295 or newer. An npm `claude.cmd` installation is not accepted for serving. |
| Join succeeds but questions time out | Check B's responder log at `~/.claude-bridge/responder.log`; confirm Claude Code is logged in on B, model access is available, and the responder process is running. |
| Responder says not logged in | Run Claude Code interactively on B and complete `/login`. The responder ignores normal settings sources, so authentication must be available outside a user `settings.json` configuration. |
| Another question is still pending (`409`) | Wait for the active question to finish or expire (up to 130 seconds), then retry. |
| Relay returns `401` | The session may be revoked, expired, or lost after a relay restart. Create a fresh invite and join again. |
| Relay connection fails | Check `BRIDGE_RELAY_URL`, network access, hosting status and any ngrok tunnel. A changed tunnel URL requires a new pairing. |
| Relay returns `429` | You reached a relay/responder rate limit. Wait for the applicable hourly window to reset. |
| Answers refer to the wrong or empty project | The answering side started Claude Code from the wrong directory. Revoke the pairing, start from the intended repository root, and pair again. |
| Windows responder does not start | Confirm `claude.exe` is discoverable on `PATH`, meets the minimum version, and that Python is available. Inspect `responder.log`. |

For a detailed walkthrough and negative security tests, see [docs/TWO-MACHINE-TEST.md](docs/TWO-MACHINE-TEST.md).

## Uninstall and cleanup

1. Revoke active network pairings from either side:

   ```text
   Revoke the bridge session.
   ```

2. Stop any self-hosted relay or ngrok tunnel.
3. Remove the plugin:

   ```bash
   claude plugin uninstall agent-bridge
   ```

4. If you also want to remove local state and audit logs, close Claude Code and delete the state directory:
   - macOS/Linux: `~/.claude-bridge`
   - Windows: `%USERPROFILE%\\.claude-bridge`

Deleting the state directory removes local pairing state and logs; it does not uninstall Python or Claude Code.

## Development and tests

Clone the repository if you want to inspect or contribute to the implementation:

```bash
git clone https://github.com/AgencyBee/agent_bridge.git
cd agent_bridge
```

The code uses Python's standard library. Run the test suite from the repository root:

```bash
python3 -m unittest -v
```

Run an individual test module:

```bash
python3 -m unittest tests.test_responder -v
```

The GitHub Actions workflow runs tests on Linux, macOS and Windows, including Python 3.9 and 3.14 on selected operating systems. It also performs a real Claude Code executable/version check in the Windows CI job. These tests validate the implementation and guard logic; they do not constitute a complete manual cross-machine acceptance test.

Contributions should include tests for behaviour changes, especially around path confinement, responder permissions, pairing lifecycle and platform-specific process handling. Do not weaken the read-only guard, deny rules or output redaction to make a test pass.

## Documentation

- [Team setup guide](docs/TEAM-SETUP.md) — Discord server, bots, invites and everyday use.
- [Two-machine test guide](docs/TWO-MACHINE-TEST.md) — detailed pairing, relay setup, negative security tests and teardown.
- [Bridge skill instructions](skills/bridge/SKILL.md) — tool workflows and confirmation rules.
- [Plugin manifest](.claude-plugin/plugin.json) — plugin metadata and MCP server entry point.
- [Relay implementation](relay/relay.py) — HTTP relay and session storage.
- [Bridge MCP server](server/bridge.py) — local and cross-machine bridge tools.
- [Responder implementation](server/responder.py) — read-only responder, path guard and output redaction.
