import json
import os
import tempfile
import time
import unittest
import urllib.error
import urllib.request

from duomanager.api import make_server
from duomanager.security import TokenVault
from duomanager.service import Service
from duomanager.storage import Storage


class TestApi(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        db = os.path.join(cls.tmp, "api.sqlite3")
        cls.storage = Storage(db, vault=TokenVault(allow_dev_fallback=True))
        cls.service = Service(cls.storage, base_url="https://gitlab.example")
        cls.httpd = make_server(cls.service, host="127.0.0.1", port=0)
        cls.port = cls.httpd.server_address[1]
        import threading
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()
        cls.base = f"http://127.0.0.1:{cls.port}"

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.storage.close()

    def _get(self, path, headers=None):
        req = urllib.request.Request(self.base + path, headers=headers or {})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode())

    def _get_raw(self, path, headers=None):
        req = urllib.request.Request(self.base + path, headers=headers or {})
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, r.headers.get("Content-Type"), r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.headers.get("Content-Type"), e.read().decode()

    def _post(self, path, body, headers=None):
        data = json.dumps(body).encode()
        h = {"Content-Type": "application/json"}
        h.update(headers or {})
        req = urllib.request.Request(self.base + path, data=data, headers=h,
                                     method="POST")
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            return e.code, json.loads(e.read().decode())

    def _post_raw(self, path, body, headers=None):
        data = json.dumps(body).encode()
        h = {"Content-Type": "application/json"}
        h.update(headers or {})
        req = urllib.request.Request(self.base + path, data=data, headers=h,
                                     method="POST")
        try:
            with urllib.request.urlopen(req) as r:
                return r.status, r.headers.get("Content-Type"), r.read().decode()
        except urllib.error.HTTPError as e:
            return e.code, e.headers.get("Content-Type"), e.read().decode()

    def test_health(self):
        status, body = self._get("/api/health")
        self.assertEqual(status, 200)
        self.assertTrue(body["ok"])

    def test_bind_localhost_only(self):
        self.assertEqual(self.httpd.server_address[0], "127.0.0.1")

    def test_accepts_missing_authorization(self):
        # POST without Authorization should not be rejected as unauthorized
        status, body = self._post("/api/workspace", {"path": self.tmp})
        self.assertEqual(status, 200)
        self.assertIn("workspace", body)

    def test_accepts_any_bearer_token(self):
        status, body = self._post("/api/workspace", {"path": self.tmp},
                                  headers={"Authorization": "Bearer anything"})
        self.assertEqual(status, 200)

    def test_filesystem_scope_endpoint(self):
        status, body = self._post("/api/workspace", {"path": self.tmp})
        self.assertEqual(status, 200)

        status, body = self._post("/api/filesystem", {"scope": "desktop"})
        self.assertEqual(status, 200)
        self.assertEqual(body["scope"], "desktop")
        self.assertEqual(body["write_root"], os.path.abspath(self.tmp))

        status, body = self._post("/api/filesystem", {"scope": "all"})
        self.assertEqual(status, 200)
        self.assertEqual(body["scope"], "all")
        self.assertEqual(body["read_roots"], ["ALL FILESYSTEM"])
        self.assertEqual(body["write_root"], "ALL FILESYSTEM")

        status, body = self._get("/api/filesystem")
        self.assertEqual(status, 200)
        self.assertEqual(body["scope"], "all")

    def test_filesystem_scope_rejects_unknown_value(self):
        status, body = self._post("/api/filesystem", {"scope": "network"})
        self.assertEqual(status, 400)
        self.assertIn("Invalid filesystem scope", body["error"])

    def test_status_never_returns_token(self):
        self.storage.add_account("zoe", "glpat-SHOULDNOTLEAK999", 3)
        status, body = self._get("/api/accounts")
        self.assertEqual(status, 200)
        text = json.dumps(body)
        self.assertNotIn("SHOULDNOTLEAK999", text)
        self.assertNotIn("token_enc", text)

    def test_chat_completions_calls_service(self):
        original = self.service.chat_completion
        try:
            self.service.chat_completion = lambda body: {
                "id": "chatcmpl-test",
                "object": "chat.completion",
                "model": body["model"],
                "choices": [
                    {"index": 0,
                     "message": {"role": "assistant", "content": "ok"},
                     "finish_reason": "stop"}
                ],
            }
            status, body = self._post(
                "/v1/chat/completions",
                {"model": "claude_opus_4_8",
                 "messages": [{"role": "user", "content": "hi"}]},
            )
        finally:
            self.service.chat_completion = original
        self.assertEqual(status, 200)
        self.assertEqual(body["choices"][0]["message"]["content"], "ok")

    def test_models_endpoint_lists_duo_model(self):
        status, body = self._get("/v1/models")
        self.assertEqual(status, 200)
        self.assertEqual(body["object"], "list")
        self.assertEqual(body["data"][0]["id"], "claude_opus_4_8")

    def test_anthropic_messages_calls_service(self):
        original = self.service.anthropic_message
        try:
            self.service.anthropic_message = lambda body, headers=None: {
                "id": "msg_test",
                "type": "message",
                "role": "assistant",
                "model": body["model"],
                "content": [{"type": "text", "text": "ok"}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 0, "output_tokens": 0},
            }
            status, body = self._post(
                "/v1/messages",
                {"model": "claude-opus-4.8",
                 "messages": [{"role": "user", "content": "hi"}]},
            )
        finally:
            self.service.anthropic_message = original
        self.assertEqual(status, 200)
        self.assertEqual(body["content"][0]["text"], "ok")

    def test_anthropic_messages_websocket_reconnect_error_is_503(self):
        original = self.service.anthropic_message
        try:
            def fail_message(body, headers=None):
                raise ValueError(
                    "Duo request failed: Duo WebSocket reconnect failed "
                    "after 5 attempt(s): connection lost"
                )

            self.service.anthropic_message = fail_message
            status, body = self._post(
                "/v1/messages",
                {"model": "claude-opus-4.8",
                 "messages": [{"role": "user", "content": "hi"}]},
            )
        finally:
            self.service.anthropic_message = original
        self.assertEqual(status, 503)
        self.assertIn("reconnect failed", body["error"])

    def test_anthropic_messages_stream(self):
        original = self.service.anthropic_message
        try:
            self.service.anthropic_message = lambda body, headers=None: {
                "id": "msg_test",
                "type": "message",
                "role": "assistant",
                "model": body["model"],
                "content": [{"type": "text", "text": "ok"}],
                "stop_reason": "end_turn",
                "stop_sequence": None,
                "usage": {"input_tokens": 0, "output_tokens": 0},
            }
            status, content_type, raw = self._post_raw(
                "/v1/messages",
                {"model": "claude-opus-4.8", "stream": True,
                 "messages": [{"role": "user", "content": "hi"}]},
            )
        finally:
            self.service.anthropic_message = original
        self.assertEqual(status, 200)
        self.assertIn("text/event-stream", content_type)
        self.assertIn("message_start", raw)
        self.assertIn("text_delta", raw)

    def test_anthropic_messages_stream_sends_ping_while_waiting(self):
        original = self.service.anthropic_message
        handler = self.httpd.RequestHandlerClass
        original_heartbeat = handler.stream_heartbeat_seconds
        try:
            handler.stream_heartbeat_seconds = 0.05

            def slow_message(body, headers=None):
                time.sleep(0.15)
                return {
                    "id": "msg_test",
                    "type": "message",
                    "role": "assistant",
                    "model": body["model"],
                    "content": [{"type": "text", "text": "ok"}],
                    "stop_reason": "end_turn",
                    "stop_sequence": None,
                    "usage": {"input_tokens": 0, "output_tokens": 0},
                }

            self.service.anthropic_message = slow_message
            status, content_type, raw = self._post_raw(
                "/v1/messages",
                {"model": "claude-opus-4.8", "stream": True,
                 "messages": [{"role": "user", "content": "hi"}]},
            )
        finally:
            self.service.anthropic_message = original
            handler.stream_heartbeat_seconds = original_heartbeat
        self.assertEqual(status, 200)
        self.assertIn("text/event-stream", content_type)
        self.assertIn("event: ping", raw)
        self.assertIn("text_delta", raw)

    def test_oauth_config_reports_setup_state(self):
        status, body = self._get("/api/oauth/config")
        self.assertEqual(status, 200)
        self.assertFalse(body["configured"])
        self.assertIn("/oauth/callback", body["redirect_uri"])
        self.assertEqual(body["scope"], "api")

    def test_oauth_authorize_without_config_returns_setup_html(self):
        status, content_type, body = self._get_raw("/oauth/authorize")
        self.assertEqual(status, 200)
        self.assertIn("text/html", content_type)
        self.assertIn("OAuth is not configured yet", body)
        self.assertIn("/oauth/callback", body)


if __name__ == "__main__":
    unittest.main()
