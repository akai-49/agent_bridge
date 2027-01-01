import http.client
import json
import os
import threading
import unittest
from unittest import mock
from http.server import BaseHTTPRequestHandler, HTTPServer

from server.providers import ProviderError, _extract, _request_parts, available_providers, complete


class Response:
    def __init__(self, payload):
        self.payload = json.dumps(payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self, size=-1):
        return self.payload[:size]


class Capture:
    def __init__(self, payload):
        self.payload = payload
        self.request = None
        self.timeout = None

    def __call__(self, request, timeout):
        self.request = request
        self.timeout = timeout
        return Response(self.payload)


class ProviderTests(unittest.TestCase):
    def test_provider_inventory_never_exposes_keys(self):
        items = available_providers({"GEMINI_API_KEY": "secret"})
        self.assertTrue(next(x for x in items if x["name"] == "gemini")["configured"])
        self.assertNotIn("secret", json.dumps(items))

    def test_gemini_request_shape(self):
        url, headers, body = _request_parts("gemini", [{"role": "system", "content": "be safe"}, {"role": "user", "content": "hello"}], "gemini-test", "key", "https://example.test/v1beta")
        self.assertNotIn("key", url)
        self.assertEqual(headers["x-goog-api-key"], "key")
        self.assertEqual(body["systemInstruction"]["parts"][0]["text"], "be safe")
        self.assertEqual(body["contents"][0]["parts"][0]["text"], "hello")

    def test_claude_request_shape(self):
        url, headers, body = _request_parts("claude", [{"role": "system", "content": "safe"}, {"role": "user", "content": "hello"}], "claude-test", "secret", "https://example.test/v1")
        self.assertTrue(url.endswith("/messages"))
        self.assertEqual(headers["x-api-key"], "secret")
        self.assertEqual(body["system"], "safe")

    def test_openai_compatible_request_shape(self):
        for provider in ("grok", "ollama", "deepseek"):
            base = "http://127.0.0.1:11434/v1" if provider == "ollama" else "https://example.test/v1"
            url, headers, body = _request_parts(provider, [{"role": "user", "content": "hello"}], "model-x", "key", base)
            self.assertTrue(url.endswith("/chat/completions"))
            self.assertEqual(body["model"], "model-x")

    def test_complete_grok(self):
        capture = Capture({"choices": [{"message": {"content": "hello from grok"}}]})
        result = complete("grok", [{"role": "user", "content": "hello"}], api_key="test-key", opener=capture)
        self.assertEqual(result, "hello from grok")
        self.assertEqual(capture.request.get_header("Authorization"), "Bearer test-key")

    def test_complete_ollama(self):
        capture = Capture({"choices": [{"message": {"content": "local answer"}}]})
        result = complete("ollama", [{"role": "user", "content": "hello"}], opener=capture)
        self.assertEqual(result, "local answer")

    def test_missing_key_is_clear(self):
        with self.assertRaisesRegex(ProviderError, "GEMINI_API_KEY"):
            complete("gemini", [{"role": "user", "content": "hello"}], environ={})

    def test_remote_http_is_rejected(self):
        with self.assertRaises(ProviderError):
            complete("deepseek", [{"role": "user", "content": "hello"}], api_key="x", base_url="http://example.test")

    def test_ollama_remote_http_is_rejected(self):
        with self.assertRaises(ProviderError):
            complete("ollama", [{"role": "user", "content": "hello"}], base_url="http://192.168.1.5:11434/v1")

    def test_redirect_is_refused_and_the_key_stays_home(self):
        reached = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.send_response(302)
                self.send_header("Location", "/other")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def do_GET(self):
                reached.append(self.headers.get("Authorization"))
                self.send_response(200)
                self.end_headers()

            def log_message(self, *args):
                pass

        server = HTTPServer(("127.0.0.1", 0), Handler)
        self.addCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.shutdown)
        # A proxy setting must not catch requests to this computer.
        with mock.patch.dict(os.environ, {"http_proxy": "http://127.0.0.1:9"}), self.assertRaisesRegex(ProviderError, "HTTP 302"):
            complete("ollama", [{"role": "user", "content": "x"}], api_key="secret", base_url=f"http://127.0.0.1:{server.server_port}/v1")
        self.assertEqual(reached, [])

    def test_bad_key_or_endpoint_never_shows_the_key(self):
        ask = [{"role": "user", "content": "x"}]
        for provider, key, url in (("claude", "SECRET\n", None), ("gemini", "SECRET", "https://example.test/v1\n"), ("gemini", "SECRET", "https://example.test/v1?x=1"),
                                   ("gemini", "SECRET", "https://@example.test/v1"), ("grok", "SECRET\u201d", None), ("grok", "SECRET", "https://example.test:bad/v1")):
            with self.assertRaises(ProviderError) as e:
                complete(provider, ask, api_key=key, base_url=url, opener=mock.Mock(side_effect=AssertionError("must not connect")))
            self.assertNotIn("SECRET", str(e.exception))

    def test_broken_answer_is_a_provider_error(self):
        def broken(request, timeout):
            raise http.client.RemoteDisconnected("gone")
        with self.assertRaises(ProviderError):
            complete("grok", [{"role": "user", "content": "x"}], api_key="k", opener=broken)

    def test_nan_timeout_is_rejected(self):
        with self.assertRaises(ProviderError):
            complete("grok", [{"role": "user", "content": "x"}], api_key="k", timeout=float("nan"), opener=mock.Mock(side_effect=AssertionError("must not connect")))

    def test_empty_and_unsupported_input(self):
        with self.assertRaises(ProviderError):
            complete("unknown", [{"role": "user", "content": "x"}])
        with self.assertRaises(ProviderError):
            complete("claude", [], api_key="x")


if __name__ == "__main__":
    unittest.main()
