# Agent Bridge Dashboard

A local, read-only dashboard for inspecting Agent Bridge peer registration, explicit grant counts, and unread inbox message counts.

## Run

From the repository root:

```bash
python3 -m server.dashboard
```

Open <http://127.0.0.1:8765>.

The server binds only to loopback. It does not expose a LAN-facing dashboard, and it does not mutate bridge state. Use the existing Agent Bridge commands/tools to create pairings, grant or revoke access, and send messages.

## Data handling

- Reads the existing `BRIDGE_HOME` state directory (default: `~/.claude-bridge`).
- Does not return project folder paths, pairing tokens, relay URLs, API keys, message bodies, or audit log contents.
- The status API is `GET /api/status` and is read-only.
- Do not put this server behind a public reverse proxy. The dashboard is intentionally a local operator view.

This first dashboard release is a monitoring surface, not a replacement for the Claude Code plugin or the encrypted relay.
