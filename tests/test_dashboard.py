import http.client
import json
import os
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from server import dashboard
from server.store import jwrite


class DashboardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        env = mock.patch.dict(os.environ, {"BRIDGE_HOME": tmp.name})
        env.start()
        self.addCleanup(env.stop)
        server = ThreadingHTTPServer(("127.0.0.1", 0), dashboard.Handler)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        self.port = server.server_port

    def get(self, path, host):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        self.addCleanup(conn.close)
        conn.request("GET", path, headers={"Host": host})
        response = conn.getresponse()
        return response.status, response.read()

    def test_unread_counts_messages_in_every_peer_inbox(self):
        # Same layout as bridge_send: inbox/<peer>/<id>.json, one message per file.
        for name in ("a/1.json", "a/2.json", "b/3.json"):
            jwrite(self.home / "inbox" / name, {"from": "x", "text": "private text", "ts": 1})
        self.assertEqual(dashboard.snapshot()["unread_messages"], 3)
        self.assertNotIn("private text", json.dumps(dashboard.snapshot()))

    def test_only_local_host_names_are_answered(self):
        for host in ("127.0.0.1:8765", "localhost:8765", "LOCALHOST"):
            self.assertEqual(self.get("/api/status", host)[0], 200, host)
        for host in ("evil.example", "evil.example:8765", "127.0.0.1.evil.example", "", "[bad"):
            for path in ("/api/status", "/"):
                status, body = self.get(path, host)
                self.assertEqual(status, 403, host)
                self.assertNotIn(b"peers", body)


if __name__ == "__main__":
    unittest.main()
