"""Local, read-only Agent Bridge dashboard.

Run with: python3 -m server.dashboard
The server binds to loopback only and exposes a small, read-only status API.
"""
from __future__ import annotations

import json
import mimetypes
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from server.store import get_home, jread

ROOT = Path(__file__).resolve().parent.parent / "dashboard"
HOST = "127.0.0.1"
PORT = 8765


def snapshot() -> dict:
    """Return a deliberately minimal status view; never expose file paths or secrets."""
    home = get_home()
    peers = jread(home / "peers.json", {})
    grants = jread(home / "grants.json", [])
    if not isinstance(peers, dict):
        peers = {}
    if not isinstance(grants, list):
        grants = []
    peer_rows = []
    for name, value in sorted(peers.items()):
        if not isinstance(value, dict):
            continue
        peer_rows.append({
            "name": str(name),
            "last_seen": value.get("seen") if isinstance(value.get("seen"), int) else None,
            "incoming_grants": sum(1 for g in grants if isinstance(g, dict) and g.get("owner") == name),
            "outgoing_grants": sum(1 for g in grants if isinstance(g, dict) and g.get("grantee") == name),
        })
    inbox_dir = home / "inbox"
    unread = 0
    if inbox_dir.is_dir():
        for item in inbox_dir.glob("*.json"):
            records = jread(item, [])
            if isinstance(records, list):
                unread += sum(1 for record in records if isinstance(record, dict) and not record.get("read"))
    return {
        "peers": peer_rows,
        "peer_count": len(peer_rows),
        "grant_count": len(grants),
        "unread_messages": unread,
        "state_directory": str(home.name),
    }


class Handler(BaseHTTPRequestHandler):
    server_version = "AgentBridgeDashboard/0.1"

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        path = urlsplit(self.path).path
        if path == "/api/status":
            body = json.dumps(snapshot(), ensure_ascii=False).encode("utf-8")
            self._send(200, body, "application/json; charset=utf-8")
            return
        relative = "index.html" if path in ("/", "") else path.lstrip("/")
        target = (ROOT / relative).resolve()
        try:
            target.relative_to(ROOT.resolve())
        except ValueError:
            self._send(403, b"Forbidden", "text/plain; charset=utf-8")
            return
        if not target.is_file():
            self._send(404, b"Not found", "text/plain; charset=utf-8")
            return
        content_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        self._send(200, target.read_bytes(), content_type + ("; charset=utf-8" if content_type.startswith(("text/", "application/javascript")) else ""))

    def log_message(self, fmt: str, *args) -> None:
        # Keep the local console quiet; HTTP access logs can reveal visited paths.
        return


def main() -> None:
    ROOT.mkdir(parents=True, exist_ok=True)
    server = ThreadingHTTPServer((HOST, PORT), Handler)
    print(f"Agent Bridge dashboard: http://{HOST}:{PORT}")
    print("Read-only local view. Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
