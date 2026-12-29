# agent-bridge

## Multi-LLM provider adapters (preview)

The `feature/multi-llm-agents` branch adds a provider-neutral text-completion layer for Gemini, Claude, Grok, Ollama and DeepSeek. See [docs/MULTI_LLM_PROVIDERS.md](docs/MULTI_LLM_PROVIDERS.md) for configuration, example usage and current integration boundaries. This first stage does not yet replace the existing Claude Code read-only responder; filesystem tool execution remains Claude-specific until equivalent provider tool guards are implemented and tested.

Local plugin: Claude sessions in different project folders share files/messages via explicit grants, or answer questions across machines via an encrypted relay.

## Quick start
1. Install: `claude plugin marketplace add akai-49/agent_bridge` then `claude plugin install agent-bridge@agent-bridge` (then restart Claude).
2. On A: `"create a bridge invite"` (copies a `brg1....` token).
3. On B: `"join with this token: brg1...."` (confirm the relay URL, then ask questions from A).

Update: `claude plugin marketplace update agent-bridge`, then `claude plugin update agent-bridge@agent-bridge`, then restart Claude.
Full two-machine walkthrough: `docs/TWO-MACHINE-TEST.md`.
Requires python3 (stdlib only). State: `~/.claude-bridge` (override with `BRIDGE_HOME`).

Local use: in project A: `"bridge whoami"` -> `"grant read to <B>"`. In project B: `"list files in <A>"`, `"grep <pattern> in <A>"`, `"read notes.md from <A>"`, `"send <A> a message"`.

## Windows (experimental)
The tests run on macOS, Linux, and Windows, but nobody has yet used the plugin on a real Windows laptop.

- `python3 --version` must work in a new terminal before installing the plugin. If it does not, install the **Python install manager** from python.org (older standalone installers have no `python3` command) and accept the offer to add its folder (`%LocalAppData%\Python\bin`) to `PATH`.
- Answering a peer's questions (`bridge_join`, `bridge_serve`) needs Claude Code from the native Windows installer (`claude.exe`, not the npm version) and version `2.1.295` or later. Otherwise the plugin refuses, because it could not guarantee the read-only guard. Asking questions works without this.
- Files in `%USERPROFILE%\.claude-bridge` are protected by your Windows account, not by file mode `0600`.

## Cross-machine mode

Cross-machine mode allows an agent on Machine A to ask questions about code on Machine B through an authenticated relay. Machine B answers automatically using a detached read-only responder daemon.

### 1. Relay
`bridge_invite(relay_url=None)` picks the relay URL in order: the `relay_url` argument, the `BRIDGE_RELAY_URL` env var, or the built-in default `https://agent-bridge-htg7.onrender.com`. Relay URLs must use `https://`, except `localhost`, `127.0.0.1`, or `::1`.
`BRIDGE_RELAY_KEY` is only sent to the relay in `BRIDGE_RELAY_URL`, or to one you name explicitly when that is unset.

> **Default relay caveat:** The built-in default runs on Render's free plan, so it can be asleep or unavailable, and any restart loses pairings. If you need reliability, run your own relay and set `BRIDGE_RELAY_URL`.

To run your own relay locally and expose it over HTTPS:
```bash
python3 relay/relay.py --port 8080
ngrok http 8080
```
Alternatively, deploy to Render using `render.yaml` (see `docs/TWO-MACHINE-TEST.md`).

### 2. Pairing & Question Flow
1. **Invite (Machine A):** Call `bridge_invite(relay_url=None)`. Returns a single-use pairing token containing the relay URL, invite ID, join secret, and end-to-end key: `brg1.<relay>.<invite_id>.<join_secret>.<e2e_key>`.
2. **Join (Machine B):** Show the user the relay host from the token to confirm. Once confirmed with `'yes'`, call `bridge_join(token=..., confirm_relay=...)`. B exchanges the token for `session_b` and spawns a background `responder.py` daemon rooted at B's repository.
3. **Ask (Machine A):** Call `bridge_ask(question="...")`. The question is end-to-end encrypted and HMAC-signed with `e2e_key`, routed through the relay, verified and answered on B, encrypted and signed back, and verified on A.
4. **Revoke:** Call `bridge_net_revoke()` from either side to terminate the session on the relay and stop responder daemons.

Pairings are per folder:
- Re-pairing in the same folder ends that folder's old session and stops its responder.
- Different folders keep separate pairings.
- An invite cannot be joined from the folder that created it.

### Both directions
By default, Machine B answers questions asked by Machine A. Answering on Machine A is opt-in:
1. **Serve (Machine A):** In Claude on Machine A:
   `"Serve this folder to the bridge."`
   Claude shows the folder path and confirms that the peer's agent will be able to read files inside it. When confirmed with `"yes"`, Claude calls `bridge_serve(confirm_folder="<path>")` and spawns a read-only responder daemon for Machine A.
2. **Ask (Machine B):** In Claude on Machine B:
   `"Ask the frontend bridge: how is the user profile page structured?"`
   Claude calls `bridge_ask(question="...")`, encrypted and signed for A's responder.

> **Compatibility:** `0.3.2`, `0.3.1`, `0.3.0`, and `0.2.0` can talk to each other; `0.1.x` cannot talk to any of them. Updating from `0.3.x` needs no new pairing; pairings from `0.2.0` must still be redone.

### 3. Read-Only Responder Security
- B's responder runs `claude -p` with `--tools Read,Grep,Glob`, `--allowedTools Read,Grep,Glob`, `--disallowedTools`, `--strict-mcp-config`, `--setting-sources ""`, `--disable-slash-commands`, `--no-session-persistence`, `--model sonnet`, `--max-turns 8`, and `--settings` (a `PreToolUse` hook running `responder.py --guard`).
- The responder ignores the user's own settings (`--setting-sources ""`) and MCP servers (`--strict-mcp-config`), and uses Sonnet (`--model sonnet`).
- `--disallowedTools` blocks `Bash`, `Edit`, `Write`, `WebFetch`, `WebSearch`, and `Read`/`Grep`/`Glob` on `/etc/**`, `**/.env*`, `**/.git/**`, `**/.ssh/**`, `**/.aws/**`, `**/*.pem`, `**/*.key`, `**/id_rsa*`, `**/id_ed25519*`, `**/*credential*`, `**/*secret*`, `**/.npmrc`, `**/.*`, `**/.*/**`, `**/*.env`, `**/*.env.*`, `**/*.ini`, `**/*.cfg`, `**/*.conf`, `**/*.properties`, `**/*.tfvars`, `**/*.tfstate*`, `**/*.p12`, `**/*.pfx`, and `**/*.jks`.
- `--guard` runs on every `Read`, `Grep`, and `Glob` call to confine paths inside the repository root, block `..` traversal, `~`, symlinks escaping the repo, and dotfiles/hidden paths, and restrict `Read` (and `Grep` on existing files) to allowlisted text/code extensions.
- Relay HTTP redirects are refused so bearer tokens are never forwarded.
- Execution environment is scrubbed (passes only `PATH`, `HOME`, `USER`, and `LOGNAME`; on Windows it additionally passes the standard Windows folder variables `SYSTEMROOT`, `USERPROFILE`, `HOMEDRIVE`, `HOMEPATH`, `APPDATA`, `LOCALAPPDATA`, `PATHEXT`, `TEMP`, `TMP`, and `COMSPEC`).
- Output is scrubbed with automated regex redaction (AWS keys, private keys, `sk-`/`gh*`/`xox*`/`github_pat_` tokens, Google keys, `KEY=` assignments, `name: value` settings, URL passwords, bearer tokens).
- All requests, questions, answers, and rejections are logged to `~/.claude-bridge/audit.jsonl`.

### 4. Operational Limits
- **Question size:** Maximum 4096 bytes per question.
- **In-flight limit:** Exactly 1 in-flight question per asker per session (subsequent asks return 409 until answered; an unanswered question expires after 130 seconds).
- **Rate limits:** Maximum 20 questions/hour per asker per session on the relay; responder enforces a local budget of 30/hour and 200/day.
- **Timeouts:** 120-second execution timeout on B; 130-second poll wait on A.
- **Lifetimes:** 15-minute single-use token TTL; session length is set by the relay (`RELAY_SESSION_TTL_HOURS`, default 8 hours).

### 5. Known Limits
- **Source secret leakage:** Automated redaction is a safety net only — it filters known credentials, but hardcoded secrets in source code files can potentially leak if paraphrased by the language model. Never commit plain secrets to source repositories.

## Public / open relay
Run one shared relay for many developers without handing everyone a key.

| Env var | Default | Meaning |
|---|---|---|
| `RELAY_OPEN=1` (or `--open`) | off | Allow a public bind with no `RELAY_KEY`. If `RELAY_KEY` is also set, `/invite` still requires it. |
| `RELAY_TRUST_PROXY` | unset (`0`) | Number of proxies in front of the relay; rate-limits by that entry from the right of `X-Forwarded-For` (`2` on Render, `1` behind a single nginx, unset otherwise). |
| `RELAY_INVITES_PER_IP_HOUR` | 10 | Invites per client IP per hour (429 beyond). |
| `RELAY_JOIN_FAILS_PER_IP_HOUR` | 30 | Failed joins per IP per hour (429). |
| `RELAY_MAX_PENDING_INVITES` / `RELAY_MAX_SESSIONS` | 1000 / 500 | Global caps (503 `relay_full`). |
| `RELAY_SESSION_TTL_HOURS` | 8 | Session length in hours. |
| `RELAY_DB` | `relay.db` | SQLite path. Put it on a persistent disk or pairings reset on restart (free Render is ephemeral). |

- Questions and answers are **end-to-end encrypted** (HMAC-SHA256 CTR + encrypt-then-MAC, key only inside the invite token). The operator sees ciphertext, plus metadata: IPs, timing, sizes.
- Expired invites/sessions are purged automatically; request bodies over 256 KB are rejected.
- **Compatibility:** `0.3.2`, `0.3.1`, `0.3.0`, and `0.2.0` can talk to each other; `0.1.x` cannot talk to any of them. Clients only need `BRIDGE_RELAY_KEY` if the relay sets `RELAY_KEY`.
