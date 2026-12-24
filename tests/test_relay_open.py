from __future__ import annotations
import http.client
import json
import os
import socket
import sqlite3
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from relay.relay import RelayHandler, make_server, validate_bind


class OpenRelayBase(unittest.TestCase):
    key = None

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / "r.db")
        self.now = 1_700_000_000.0
        self.server = make_server(self.db, "127.0.0.1", 0, clock=lambda: self.now, relay_key=self.key)
        self.port = self.server.server_address[1]
        threading.Thread(target=lambda: self.server.serve_forever(poll_interval=0.05), daemon=True).start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def req(self, method, path, body=b"{}", headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        h = dict(headers or {})
        h["Content-Length"] = str(len(body))
        c.request(method, path, body=body, headers=h)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, data

    def invite(self, headers=None):
        st, data = self.req("POST", "/invite", headers=headers)
        return st, (json.loads(data) if st == 200 else {})

    def join(self, inv, headers=None):
        body = json.dumps({"invite_id": inv["invite_id"], "join_secret": inv["join_secret"]}).encode()
        return self.req("POST", "/join", body, headers)


class TestOpenMode(OpenRelayBase):
    def test_invite_without_key_when_none_configured(self):
        self.assertEqual(self.invite()[0], 200)

    def test_validate_bind(self):
        self.assertIsNotNone(validate_bind("0.0.0.0", None, False))
        self.assertIsNone(validate_bind("0.0.0.0", None, True))
        self.assertIsNone(validate_bind("0.0.0.0", "k", False))
        self.assertIsNone(validate_bind("127.0.0.1", None, False))

    def test_invite_per_ip_limit_slides(self):
        self.server.invites_per_ip_hour = 3
        for _ in range(3):
            self.assertEqual(self.invite()[0], 200)
        self.assertEqual(self.invite()[0], 429)
        self.now += 3601
        self.assertEqual(self.invite()[0], 200)

    def test_proxy_header_rightmost_only_when_trusted(self):
        self.server.invites_per_ip_hour = 1
        # not trusted: header ignored, same peer ip -> second is limited even with different XFF
        self.assertEqual(self.invite({"X-Forwarded-For": "1.1.1.1"})[0], 200)
        self.assertEqual(self.invite({"X-Forwarded-For": "2.2.2.2"})[0], 429)
        self.now += 3601
        self.server.trust_proxy = True
        self.assertEqual(self.invite({"X-Forwarded-For": "6.6.6.6, 9.9.9.9"})[0], 200)
        # spoofed leftmost differs but rightmost (proxy-added) is the same -> limited
        self.assertEqual(self.invite({"X-Forwarded-For": "7.7.7.7, 9.9.9.9"})[0], 429)
        self.assertEqual(self.invite({"X-Forwarded-For": "7.7.7.7, 8.8.8.8"})[0], 200)

    def test_join_fail_limit(self):
        self.server.join_fails_per_ip_hour = 3
        bad = json.dumps({"invite_id": "nope", "join_secret": "x"}).encode()
        for _ in range(3):
            self.assertEqual(self.req("POST", "/join", bad)[0], 401)
        self.assertEqual(self.req("POST", "/join", bad)[0], 429)

    def test_pending_invite_cap(self):
        self.server.max_pending_invites = 2
        self.server.invites_per_ip_hour = 100
        self.assertEqual(self.invite()[0], 200)
        self.assertEqual(self.invite()[0], 200)
        self.assertEqual(self.invite()[0], 503)

    def test_session_cap(self):
        self.server.max_sessions = 1
        self.server.invites_per_ip_hour = 100
        _, inv = self.invite()
        self.assertEqual(self.join(inv)[0], 200)
        self.assertEqual(self.invite()[0], 503)

    def test_purge_removes_expired_keeps_live(self):
        self.server.invites_per_ip_hour = 100
        _, old = self.invite()
        _, old2 = self.invite()
        self.join(old2)
        self.now += 9 * 3600
        _, live = self.invite()
        self.server.purge()
        conn = sqlite3.connect(self.db)
        ids = [r[0] for r in conn.execute("SELECT invite_id FROM invites")]
        sessions = conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0]
        conn.close()
        self.assertEqual(ids, [live["invite_id"]])
        self.assertEqual(sessions, 0)

    def test_oversize_body_413(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        try:
            c.putrequest("POST", "/invite")
            c.putheader("Content-Length", "307200")
            c.endheaders()
            r = c.getresponse()
            r.read()
            self.assertEqual(r.status, 413)
        finally:
            c.close()

    def test_proxy_hops_pick_client(self):
        self.server.trust_proxy = 2
        self.server.invites_per_ip_hour = 1
        self.assertEqual(self.invite({"X-Forwarded-For": "1.1.1.1, 104.22.0.1"})[0], 200)
        self.assertEqual(self.invite({"X-Forwarded-For": "2.2.2.2, 104.22.0.1"})[0], 200)  # other user, same proxy
        self.assertEqual(self.invite({"X-Forwarded-For": "1.1.1.1, 104.22.0.2"})[0], 429)  # same user, other proxy
        self.assertEqual(self.invite({"X-Forwarded-For": "9.9.9.9, 1.1.1.1, 104.22.0.1"})[0], 429)  # spoofed
        self.assertEqual(self.invite({"X-Forwarded-For": "3.3.3.3"})[0], 200)  # fewer entries than hops

    def test_stalled_request_is_dropped(self):
        self.assertEqual(RelayHandler.timeout, 30)  # the patch below would hide a missing default
        with patch.object(RelayHandler, "timeout", 0.3):
            with socket.create_connection(("127.0.0.1", self.port), timeout=5) as sock:
                sock.settimeout(5.0)
                sock.sendall(b"POST /invite HTTP/1.1\r\nHost: localhost\r\nContent-Length: 50\r\n\r\n")
                self.assertEqual(sock.recv(1024), b"")

    def test_repeated_forwarded_headers_cannot_escape_limit(self):
        self.server.trust_proxy = 2
        self.server.invites_per_ip_hour = 1

        def send_with(fake):
            c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
            try:
                c.putrequest("POST", "/invite")
                c.putheader("Content-Length", str(len(b"{}")))
                c.putheader("X-Forwarded-For", fake)
                c.putheader("X-Forwarded-For", "1.1.1.1, 104.22.0.1")
                c.endheaders(b"{}")
                r = c.getresponse()
                r.read()
                return r.status
            finally:
                c.close()

        self.assertEqual(send_with("9.9.9.9"), 200)
        self.assertEqual(send_with("8.8.8.8"), 429)

    def test_trust_proxy_env(self):
        for v, expected in [("2", 2), ("1", 1), ("yes", 0), ("-1", 0)]:
            with self.subTest(v=v), patch.dict(os.environ, {"RELAY_TRUST_PROXY": v}):
                srv = make_server(str(Path(self.tmp.name) / "tp.db"), "127.0.0.1", 0)
                try:
                    self.assertEqual(srv.trust_proxy, expected)
                finally:
                    srv.server_close()


class TestKeyStillEnforced(OpenRelayBase):
    key = "sekret"

    def test_wrong_key_401_right_key_200(self):
        self.assertEqual(self.invite()[0], 401)
        self.assertEqual(self.invite({"X-Relay-Key": "wrong"})[0], 401)
        self.assertEqual(self.invite({"X-Relay-Key": "sekret"})[0], 200)


if __name__ == "__main__":
    unittest.main()
