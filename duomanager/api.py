"""Local HTTP API + UI for DuoManager.

Binds to 127.0.0.1 by default. Serves:
- a single-page HTML UI at /
- JSON endpoints under /api/* and OAuth callback at /oauth/callback
- OpenAI-compatible /v1/models and /v1/chat/completions backed by the direct
  GitLab Duo workflow API. DuoManager never exposes GitLab tokens.

Authorization handling: a missing Authorization header or ANY Bearer token
is accepted for client compatibility. The bearer value is ignored and never
used as a GitLab token. GitLab tokens are never returned by any endpoint.
"""

from __future__ import annotations

import json
import queue
import threading
import uuid
import urllib.parse
import html
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import config
from .ui import render_index


def _accepts_auth(headers) -> bool:
    """Accept missing Authorization or any Bearer token (compatibility)."""
    auth = headers.get("Authorization")
    if auth is None:
        return True
    return auth.strip().lower().startswith("bearer ") or True


class Handler(BaseHTTPRequestHandler):
    service = None          # injected
    host = config.DEFAULT_HOST
    port = config.DEFAULT_PORT
    stream_heartbeat_seconds = config.DEFAULT_SSE_HEARTBEAT_SECONDS

    # -- helpers ------------------------------------------------------------
    def _send_json(self, obj, status=200):
        body = json.dumps(obj).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html, status=200):
        body = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_sse(self, events, status=200):
        body = "".join(
            f"event: {name}\n"
            f"data: {json.dumps(data)}\n\n"
            for name, data in events
        ).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _write_sse_event(self, name: str, data: dict) -> bool:
        raw = (
            f"event: {name}\n"
            f"data: {json.dumps(data, ensure_ascii=False)}\n\n"
        ).encode("utf-8")
        try:
            self.wfile.write(raw)
            self.wfile.flush()
            return True
        except (BrokenPipeError, ConnectionResetError, OSError):
            return False

    def _send_anthropic_stream(self, body: dict) -> None:
        result_queue: queue.Queue[tuple[str, object]] = queue.Queue(maxsize=1)
        request_headers = dict(self.headers)

        def run_request() -> None:
            try:
                result_queue.put((
                    "message",
                    self.service.anthropic_message(
                        body, headers=request_headers),
                ))
            except Exception as exc:  # noqa: BLE001 - sent as SSE error
                result_queue.put(("error", exc))

        threading.Thread(target=run_request, daemon=True).start()

        model = str(body.get("model") or config.DEFAULT_DUO_MODEL)
        message_id = "msg_" + uuid.uuid4().hex
        usage = {"input_tokens": 0, "output_tokens": 0}
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        base_message = {
            "id": message_id,
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": [],
            "stop_reason": None,
            "stop_sequence": None,
            "usage": usage,
        }
        if not self._write_sse_event(
            "message_start",
            {"type": "message_start", "message": base_message},
        ):
            return
        if not self._write_sse_event(
            "content_block_start",
            {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "text", "text": ""},
            },
        ):
            return

        heartbeat = max(0.05, float(self.stream_heartbeat_seconds or 5))
        while True:
            try:
                kind, payload = result_queue.get(timeout=heartbeat)
            except queue.Empty:
                if not self._write_sse_event("ping", {"type": "ping"}):
                    return
                continue

            if kind == "error":
                self._write_sse_event(
                    "error",
                    {
                        "type": "error",
                        "error": {
                            "type": "api_error",
                            "message": str(payload),
                        },
                    },
                )
                return

            message = payload if isinstance(payload, dict) else {}
            text = _anthropic_message_text(message)
            usage = message.get("usage") or usage
            if text:
                if not self._write_sse_event(
                    "content_block_delta",
                    {
                        "type": "content_block_delta",
                        "index": 0,
                        "delta": {"type": "text_delta", "text": text},
                    },
                ):
                    return
            if not self._write_sse_event(
                "content_block_stop",
                {"type": "content_block_stop", "index": 0},
            ):
                return
            stop_reason = message.get("stop_reason") or "end_turn"
            if not self._write_sse_event(
                "message_delta",
                {
                    "type": "message_delta",
                    "delta": {
                        "stop_reason": stop_reason,
                        "stop_sequence": message.get("stop_sequence"),
                    },
                    "usage": usage,
                },
            ):
                return
            self._write_sse_event("message_stop", {"type": "message_stop"})
            return

    def _read_body(self) -> dict:
        length = int(self.headers.get("Content-Length") or 0)
        if not length:
            return {}
        raw = self.rfile.read(length).decode("utf-8")
        if not raw:
            return {}
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return dict(urllib.parse.parse_qsl(raw))

    def log_message(self, fmt, *args):  # quieter logging
        pass

    @staticmethod
    def _status_for_exception(exc: Exception) -> int:
        text = str(exc).lower()
        transient_markers = (
            "duo websocket reconnect failed",
            "duo websocket receive failed",
            "connection to remote host was lost",
            "websocket returned an empty frame",
        )
        if any(marker in text for marker in transient_markers):
            return 503
        return 400

    # -- routing ------------------------------------------------------------
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        svc = self.service
        try:
            if path == "/" or path == "/index.html":
                return self._send_html(render_index(self.host, self.port))
            if path == "/api/health":
                return self._send_json({"ok": True, "service": "DuoManager"})
            if path == "/api/status":
                return self._send_json(svc.status_snapshot(self.host, self.port))
            if path == "/api/accounts":
                return self._send_json({"accounts": svc.storage.list_accounts()})
            if path == "/api/groups":
                return self._send_json({"groups": svc.storage.list_groups()})
            if path == "/api/members":
                qs = urllib.parse.parse_qs(parsed.query)
                gid = (qs.get("group_id") or [None])[0]
                group_id = int(gid) if gid else None
                return self._send_json({
                    "members": svc.storage.list_group_members(group_id)
                })
            if path == "/api/projects":
                return self._send_json({"projects": svc.storage.list_projects()})
            if path == "/api/contexts":
                return self._send_json({"contexts": svc.storage.list_contexts()})
            if path == "/api/logs":
                return self._send_json({"logs": svc.storage.list_logs()})
            if path == "/api/workspace":
                return self._send_json({"workspace": svc.workspace,
                                        "ready": svc.workspace_ready()})
            if path == "/api/filesystem":
                return self._send_json(svc.filesystem_snapshot())
            if path == "/api/oauth/config":
                redirect = svc.storage.get_setting(
                    "oauth_redirect",
                    f"http://{self.host}:{self.port}/oauth/callback")
                return self._send_json({
                    "configured": bool(
                        svc.storage.get_setting("oauth_client_id")
                        and svc.storage.get_setting("oauth_client_secret")),
                    "client_id_configured": bool(
                        svc.storage.get_setting("oauth_client_id")),
                    "client_secret_configured": bool(
                        svc.storage.get_setting("oauth_client_secret")),
                    "redirect_uri": redirect,
                    "scope": config.DEFAULT_OAUTH_SCOPE,
                    "gitlab_applications_url":
                        f"{svc.base_url.rstrip('/')}/-/profile/applications",
                    "parent_group_path":
                        svc.storage.get_setting("parent_group_path", ""),
                })
            if path == "/oauth/authorize":
                try:
                    url = svc.oauth_authorize_url()
                except ValueError as e:
                    redirect = svc.storage.get_setting(
                        "oauth_redirect",
                        f"http://{self.host}:{self.port}/oauth/callback")
                    return self._send_html(_oauth_setup_html(
                        str(e), redirect, svc.base_url), status=200)
                self.send_response(302)
                self.send_header("Location", url)
                self.end_headers()
                return
            if path == "/oauth/callback":
                qs = urllib.parse.parse_qs(parsed.query)
                code = (qs.get("code") or [""])[0]
                state = (qs.get("state") or [""])[0]
                acc = svc.oauth_handle_callback(code, state)
                return self._send_html(
                    f"<h3>Account added: {acc['username']}</h3>"
                    "<p>You can close this tab and return to DuoManager.</p>")
            if path == "/v1/models":
                return self._send_json(svc.available_models())
            return self._send_json({"error": "not found"}, status=404)
        except Exception as e:  # noqa: BLE001 - surface as JSON error
            return self._send_json(
                {"error": str(e)}, status=self._status_for_exception(e))

    def do_POST(self):
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path
        svc = self.service
        if not _accepts_auth(self.headers):
            return self._send_json({"error": "unauthorized"}, status=401)
        try:
            body = self._read_body()
            if path == "/api/workspace":
                return self._send_json(svc.set_workspace(body.get("path", "")))
            if path == "/api/filesystem":
                return self._send_json(
                    svc.set_filesystem_scope(body.get("scope", "")))
            if path == "/api/accounts":
                token = body.get("token", "")
                if not token:
                    return self._send_json({"error": "token required"}, status=400)
                discover = body.get("discover", True)
                return self._send_json(
                    svc.add_account_with_token(token, discover=bool(discover)))
            if path == "/api/accounts/discover":
                account_id = body.get("account_id")
                owned = body.get("owned", True)
                if account_id not in ("", None):
                    return self._send_json(
                        svc.discover_account_groups_report(
                            int(account_id), owned=bool(owned)))
                return self._send_json({
                    "results": svc.discover_all_account_groups(owned=bool(owned))
                })
            if path == "/api/accounts/credits":
                return self._send_json(svc.set_account_credit_status(
                    int(body["account_id"]),
                    body.get("status", "unknown"),
                    credits_remaining=body.get("credits_remaining"),
                    error=body.get("error"),
                ))
            if path == "/api/groups":
                return self._send_json(svc.add_manual_group(
                    int(body["owner_account_id"]),
                    body.get("group_path", ""),
                    project_slug=body.get("project_slug"),
                ))
            if path == "/api/groups/sync":
                if "group_id" in body and body["group_id"] not in ("", None):
                    return self._send_json(
                        svc.sync_group_members(int(body["group_id"])))
                return self._send_json({"results": svc.sync_all_groups()})
            if path == "/api/oauth/config":
                for key in ("oauth_client_id", "oauth_client_secret",
                            "oauth_redirect", "parent_group_path"):
                    if key in body and body[key] != "":
                        svc.storage.set_setting(key, body[key])
                return self._send_json({"ok": True})
            if path == "/api/provision":
                return self._send_json({"results": svc.provision()})
            if path == "/api/apply":
                cid = int(body["context_id"])
                return self._send_json(svc.apply_context(cid))
            if path == "/api/switch":
                if "context_id" in body and body["context_id"] not in ("", None):
                    return self._send_json(svc.switch_to(int(body["context_id"])))
                return self._send_json(svc.switch_auto())
            if path == "/v1/chat/completions":
                return self._send_json(svc.chat_completion(body))
            if path == "/v1/messages":
                if body.get("stream"):
                    return self._send_anthropic_stream(body)
                msg = svc.anthropic_message(body, headers=dict(self.headers))
                return self._send_json(msg)
            if path == "/v1/models":
                return self._send_json(svc.available_models())
            return self._send_json({"error": "not found"}, status=404)
        except Exception as e:  # noqa: BLE001
            return self._send_json(
                {"error": str(e)}, status=self._status_for_exception(e))

    def _openai_error(self):
        return self._send_json({
            "error": {
                "type": "duomanager_unsupported",
                "message": (
                    "DuoManager manages GitLab/Duo context only. It does not "
                    "expose GitLab tokens. Use /api/status, /api/switch and "
                    "/api/apply to manage the active context."
                ),
            }
        }, status=501)


def make_server(service, host=config.DEFAULT_HOST, port=config.DEFAULT_PORT):
    handler = type("BoundHandler", (Handler,),
                   {"service": service, "host": host, "port": port})
    httpd = ThreadingHTTPServer((host, port), handler)
    return httpd


def serve(service, host=config.DEFAULT_HOST, port=config.DEFAULT_PORT,
          block=True):
    httpd = make_server(service, host, port)
    if block:
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            httpd.shutdown()
        return httpd
    t = threading.Thread(target=httpd.serve_forever, daemon=True)
    t.start()
    return httpd


def _oauth_setup_html(message: str, redirect_uri: str, base_url: str) -> str:
    app_url = f"{base_url.rstrip('/')}/-/profile/applications"
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>DuoManager OAuth setup</title>
<style>
body{{font-family:Segoe UI,Arial,sans-serif;background:#0f1117;color:#e6e8ef;margin:0;padding:32px}}
.box{{max-width:760px;background:#1b1f2a;border:1px solid #262b38;border-radius:10px;padding:20px}}
h1{{font-size:20px;margin:0 0 12px}}
p,li{{color:#c8ceda;line-height:1.45}}
code{{background:#0a0c11;padding:3px 6px;border-radius:4px;color:#fff}}
a{{color:#9eb1ff}}
.warn{{color:#f0c36a}}
</style>
</head>
<body>
<div class="box">
<h1>OAuth is not configured yet</h1>
<p class="warn">{html.escape(message)}</p>
<p>GitLab OAuth needs a registered application before accounts can be added
through the browser login flow.</p>
<ol>
<li>Open <a href="{html.escape(app_url)}">{html.escape(app_url)}</a>.</li>
<li>Create an application named <code>DuoManager</code>.</li>
<li>Use this Redirect URI: <code>{html.escape(redirect_uri)}</code>.</li>
<li>Select the <code>api</code> scope and save.</li>
<li>Copy the Application ID and Secret back into DuoManager, then click
<code>Save config</code> and <code>Add via OAuth</code> again.</li>
</ol>
<p><a href="/">Back to DuoManager</a></p>
</div>
</body>
</html>"""


def _anthropic_message_text(message: dict) -> str:
    text = ""
    for block in message.get("content", []):
        if block.get("type") == "text":
            text += block.get("text", "")
    return text


def _anthropic_stream_events(message: dict) -> list[tuple[str, dict]]:
    text = _anthropic_message_text(message)
    base = {k: v for k, v in message.items() if k != "content"}
    base["content"] = []
    return [
        ("message_start", {"type": "message_start", "message": base}),
        ("content_block_start", {
            "type": "content_block_start",
            "index": 0,
            "content_block": {"type": "text", "text": ""},
        }),
        ("content_block_delta", {
            "type": "content_block_delta",
            "index": 0,
            "delta": {"type": "text_delta", "text": text},
        }),
        ("content_block_stop", {
            "type": "content_block_stop",
            "index": 0,
        }),
        ("message_delta", {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn", "stop_sequence": None},
            "usage": message.get("usage", {"output_tokens": 0}),
        }),
        ("message_stop", {"type": "message_stop"}),
    ]
