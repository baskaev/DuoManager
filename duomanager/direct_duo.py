"""Direct GitLab Duo REST/WebSocket client.

This mirrors GitLab's Duo workflow protocol:

1. create or reuse a Duo workflow id;
2. request ``direct_access`` metadata;
3. open ``/api/v4/ai/duo_workflows/ws``;
4. send a JSON ``startRequest`` frame;
5. collect assistant text from checkpoint ``ui_chat_log`` entries.

The protocol is internal to GitLab and can change. Failures are surfaced to the
local API caller so the user can switch GitLab contexts/tokens or fix the
protocol.
"""

from __future__ import annotations

import fnmatch
import glob
import json
import os
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from . import config
from .gitlab_client import GitLabClient, GitLabError

MAX_INLINE_GOAL_CHARS = 6000


class DirectDuoError(Exception):
    """Raised when the direct Duo protocol cannot complete."""


@dataclass
class DirectDuoContext:
    token: str
    auth_type: str
    group_path: str
    project_slug: str
    base_url: str = config.DEFAULT_GITLAB_URL


@dataclass
class DirectDuoResult:
    workflow_id: str
    answer: str
    status: str

    def as_stdout(self) -> str:
        return json.dumps(
            {
                "content": self.answer,
                "workflowId": self.workflow_id,
                "workflowStatus": self.status,
            },
            ensure_ascii=False,
        )


def run_duo_direct(context: DirectDuoContext, model: str, goal: str,
                   workspace: str, timeout: int,
                   existing_session_id: str | None = None,
                   filesystem_scope: str = config.DEFAULT_FILESYSTEM_SCOPE,
                   ) -> tuple[bool, str, str]:
    client = DirectDuoClient(
        context,
        workspace=workspace,
        timeout=timeout,
        filesystem_scope=filesystem_scope,
    )
    try:
        result = client.run(model=model, goal=goal,
                            existing_workflow_id=existing_session_id)
    except Exception as exc:  # noqa: BLE001 - normalize for service fallback
        return False, "", str(exc)
    return True, result.as_stdout(), ""


class DirectDuoClient:
    def __init__(self, context: DirectDuoContext, workspace: str,
                 timeout: int = config.DEFAULT_DUO_TIMEOUT_SECONDS,
                 filesystem_scope: str = config.DEFAULT_FILESYSTEM_SCOPE,
                 input_required_settle_seconds: float =
                 config.DEFAULT_INPUT_REQUIRED_SETTLE_SECONDS,
                 ws_keepalive_seconds: float =
                 config.DEFAULT_WS_KEEPALIVE_SECONDS,
                 ws_reconnect_attempts: int =
                 config.DEFAULT_WS_RECONNECT_ATTEMPTS,
                 ws_reconnect_backoff_seconds: float =
                 config.DEFAULT_WS_RECONNECT_BACKOFF_SECONDS):
        self.context = context
        self.workspace = os.path.abspath(workspace)
        self.filesystem_scope = self._normalize_filesystem_scope(
            filesystem_scope)
        self.timeout = timeout
        self.input_required_settle_seconds = max(
            0.0, float(input_required_settle_seconds))
        self.ws_keepalive_seconds = max(0.0, float(ws_keepalive_seconds))
        self.ws_reconnect_attempts = max(0, int(ws_reconnect_attempts))
        self.ws_reconnect_backoff_seconds = max(
            0.0, float(ws_reconnect_backoff_seconds))
        self.base_url = context.base_url.rstrip("/")
        self.api_url = f"{self.base_url}/api/v4"

    # -- public -------------------------------------------------------------
    def run(self, model: str, goal: str,
            existing_workflow_id: str | None = None) -> DirectDuoResult:
        ids = self._resolve_ids()
        goal, additional_context = self._prepare_direct_goal(goal)
        workflow_id = existing_workflow_id or self._create_workflow(
            ids, goal, additional_context=additional_context)
        token_info = self._direct_access(ids)
        ws_url = self._websocket_url(ids, model)
        answer, status = self._run_websocket(
            ws_url=ws_url,
            ids=ids,
            workflow_id=str(workflow_id),
            model=model,
            goal=goal,
            token_info=token_info,
            additional_context=additional_context,
        )
        return DirectDuoResult(
            workflow_id=str(workflow_id),
            answer=answer,
            status=status,
        )

    # -- GitLab REST --------------------------------------------------------
    def _resolve_ids(self) -> dict:
        client = GitLabClient(
            self.context.token,
            base_url=self.base_url,
            auth_type=self.context.auth_type,
        )
        group = client.find_group(self.context.group_path)
        if not group:
            raise DirectDuoError(
                f"GitLab group not found: {self.context.group_path}")

        root_path = (self.context.group_path or "").strip("/").split("/")[0]
        root_group = group
        if root_path and root_path != (group.get("full_path") or root_path):
            root_group = client.find_group(root_path) or group

        project_full_path = (
            f"{group.get('full_path') or self.context.group_path}/"
            f"{self.context.project_slug}"
        )
        project = client.find_project(project_full_path)
        if not project:
            raise DirectDuoError(
                f"GitLab project not found: {project_full_path}")

        namespace_id = (
            (project.get("namespace") or {}).get("id")
            or group.get("id")
        )
        root_namespace_id = (root_group or {}).get("id") or namespace_id
        return {
            "project_full_path": project_full_path,
            "project_id": str(project["id"]),
            "namespace_id": str(namespace_id),
            "root_namespace_id": str(root_namespace_id),
        }

    def _prepare_direct_goal(self, goal: str) -> tuple[str, list[dict]]:
        goal = str(goal or "")
        if len(goal) <= MAX_INLINE_GOAL_CHARS:
            return goal, []

        goals_dir = os.path.join(self.workspace, ".duomanager", "goals")
        os.makedirs(goals_dir, exist_ok=True)
        goal_path = os.path.abspath(
            os.path.join(goals_dir, f"goal-{uuid.uuid4().hex}.txt")
        )
        with open(goal_path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(goal)

        additional_context = [{
            "Category": "duomanager_user_request",
            "Content": json.dumps(
                {
                    "kind": "full_user_request",
                    "text": goal,
                    "fallback_file": goal_path,
                },
                ensure_ascii=False,
            ),
        }]
        short_goal = (
            "The full user request is attached in additional_context under "
            "Category=duomanager_user_request. Use that attached context as "
            "the task goal. A UTF-8 fallback copy is stored at:\n"
            f"{goal_path}\n\n"
            "Only read the fallback file if the attached context is missing. "
            "Work from the current directory and return the final answer."
        )
        return short_goal, additional_context

    def _create_workflow(self, ids: dict, goal: str,
                         additional_context: list[dict] | None = None) -> str:
        body = {
            "project_id": ids["project_full_path"],
            "goal": goal,
            "workflow_definition": "chat",
            "agent_privileges": [1, 2, 3, 4, 6, 5],
            "environment": "ide",
            "allow_agent_to_request_user": False,
        }
        if additional_context:
            body["additional_context"] = additional_context
        resp = self._request_json(
            "POST", "/ai/duo_workflows/workflows", body=body)
        workflow_id = resp.get("id")
        if workflow_id is None:
            raise DirectDuoError(
                "Duo workflow create response did not contain an id.")
        return str(workflow_id)

    def _direct_access(self, ids: dict) -> dict:
        body = {
            "workflow_definition": "chat",
            "root_namespace_id": ids["root_namespace_id"],
            "project_id": ids["project_full_path"],
        }
        resp = self._request_json(
            "POST", "/ai/duo_workflows/direct_access", body=body)
        if not isinstance(resp, dict):
            raise DirectDuoError("Invalid direct_access response.")
        return resp

    def _request_json(self, method: str, path: str,
                      body: Optional[dict] = None) -> Any:
        url = f"{self.api_url}{path}"
        headers = {"Accept": "application/json"}
        headers.update(self._gitlab_auth_headers())
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers,
                                     method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            detail = ""
            try:
                detail = exc.read().decode("utf-8")
            except Exception:
                pass
            raise DirectDuoError(
                f"GitLab REST {method} {path} failed: "
                f"HTTP {exc.code} {detail or exc.reason}"
            ) from exc
        except urllib.error.URLError as exc:
            raise DirectDuoError(
                f"GitLab REST {method} {path} failed: {exc.reason}") from exc

    def _gitlab_auth_headers(self) -> dict:
        if (self.context.auth_type or "pat").lower() == "oauth":
            return {"Authorization": f"Bearer {self.context.token}"}
        return {"PRIVATE-TOKEN": self.context.token}

    # -- WebSocket ----------------------------------------------------------
    def _websocket_url(self, ids: dict, model: str) -> str:
        parsed = urllib.parse.urlparse(self.base_url)
        scheme = "wss" if parsed.scheme == "https" else "ws"
        query = urllib.parse.urlencode({
            "project_id": ids["project_id"],
            "namespace_id": ids["namespace_id"],
            "root_namespace_id": ids["root_namespace_id"],
            "user_selected_model_identifier": model,
            "workflow_definition": "chat",
        })
        netloc = parsed.netloc
        return f"{scheme}://{netloc}/api/v4/ai/duo_workflows/ws?{query}"

    def _run_websocket(self, ws_url: str, ids: dict, workflow_id: str,
                       model: str, goal: str, token_info: dict,
                       additional_context: list[dict] | None = None
                       ) -> tuple[str, str]:
        try:
            from websocket import WebSocketTimeoutException, create_connection
        except Exception as exc:  # pragma: no cover - depends on environment
            raise DirectDuoError(
                "Python package websocket-client is required for direct mode."
            ) from exc

        request_id = str(uuid.uuid4())
        headers = self._websocket_headers(ids, request_id)
        current_token_info = token_info
        start_frame = self._start_request_frame(
            workflow_id, goal, current_token_info, additional_context)
        deadline = time.time() + max(10, int(self.timeout))
        status = "CREATED"
        last_answer = ""
        input_required_ready_at: float | None = None
        handled_action_count = 0
        ws = None
        reconnects = 0
        last_ws_error: Exception | None = None
        next_ping_at = self._next_ping_deadline()

        def reconnect_error() -> DirectDuoError:
            detail = str(last_ws_error) if last_ws_error else "unknown error"
            return DirectDuoError(
                "Duo WebSocket reconnect failed after "
                f"{reconnects} attempt(s): {detail}"
            )

        def close_ws() -> None:
            nonlocal ws
            if ws is None:
                return
            try:
                ws.close()
            except Exception:
                pass
            ws = None

        def connect_ws(is_reconnect: bool = False) -> None:
            nonlocal ws, next_ping_at, input_required_ready_at
            nonlocal current_token_info, start_frame
            if is_reconnect:
                current_token_info = self._direct_access(ids)
                start_frame = self._start_request_frame(
                    workflow_id, goal, current_token_info, additional_context)
            ws = create_connection(
                ws_url,
                header=[f"{k}: {v}" for k, v in headers.items()],
                timeout=min(30, max(5, int(self.timeout))),
                enable_multithread=True,
                origin=self.base_url,
            )
            ws.send(json.dumps(start_frame, ensure_ascii=False))
            next_ping_at = self._next_ping_deadline()
            if is_reconnect and input_required_ready_at is not None:
                input_required_ready_at = (
                    time.time() + self.input_required_settle_seconds
                )

        def reconnect(exc: Exception) -> bool:
            nonlocal reconnects, last_ws_error
            last_ws_error = exc
            close_ws()
            while (reconnects < self.ws_reconnect_attempts
                   and time.time() < deadline):
                reconnects += 1
                delay = (
                    self.ws_reconnect_backoff_seconds
                    * (2 ** max(0, reconnects - 1))
                )
                if delay > 0:
                    time.sleep(min(delay, max(0.0, deadline - time.time())))
                try:
                    connect_ws(is_reconnect=True)
                    return True
                except Exception as connect_exc:  # noqa: BLE001
                    last_ws_error = connect_exc
                    close_ws()
            return False

        def send_frame(frame: dict) -> None:
            payload = json.dumps(frame, ensure_ascii=False)
            while True:
                try:
                    ws.send(payload)
                    return
                except Exception as exc:  # noqa: BLE001
                    if not reconnect(exc):
                        raise reconnect_error() from exc

        try:
            try:
                connect_ws()
            except Exception as exc:  # noqa: BLE001
                if not reconnect(exc):
                    raise reconnect_error() from exc

            while time.time() < deadline:
                now = time.time()
                if (input_required_ready_at is not None
                        and now >= input_required_ready_at):
                    return last_answer, status
                if next_ping_at is not None and now >= next_ping_at:
                    try:
                        self._send_keepalive_ping(ws)
                        next_ping_at = self._next_ping_deadline()
                    except Exception as exc:  # noqa: BLE001
                        if not reconnect(exc):
                            raise reconnect_error() from exc
                    continue
                remaining = max(0.05, min(30.0, deadline - now))
                if input_required_ready_at is not None:
                    remaining = max(
                        0.05, min(remaining, input_required_ready_at - now))
                if next_ping_at is not None:
                    remaining = max(0.05, min(remaining, next_ping_at - now))
                ws.settimeout(remaining)
                try:
                    raw = ws.recv()
                except WebSocketTimeoutException:
                    continue
                except Exception as exc:  # noqa: BLE001
                    if (input_required_ready_at is not None
                            and time.time() >= input_required_ready_at):
                        return last_answer, status
                    if not reconnect(exc):
                        raise reconnect_error() from exc
                    continue
                if not raw:
                    continue
                if isinstance(raw, bytes):
                    raw = raw.decode("utf-8", errors="replace")
                try:
                    event = json.loads(raw)
                except json.JSONDecodeError as exc:
                    raise DirectDuoError(
                        f"Duo WebSocket returned non-JSON frame: {raw!r}"
                    ) from exc
                self._trace_ws_event(str(workflow_id), "recv", event)

                if "newCheckpoint" in event:
                    checkpoint = event["newCheckpoint"] or {}
                    status = checkpoint.get("status") or status
                    normalized_status = self._normalize_workflow_status(status)
                    answer = self._answer_from_checkpoint(checkpoint)
                    if answer:
                        last_answer = answer
                    if self._is_input_required_status(normalized_status):
                        if self._checkpoint_has_pending_action(checkpoint):
                            input_required_ready_at = None
                            continue
                        if last_answer and handled_action_count > 0:
                            return last_answer, status
                        if last_answer:
                            input_required_ready_at = (
                                time.time()
                                + self.input_required_settle_seconds
                            )
                        continue
                    input_required_ready_at = None
                    if self._is_terminal_status(normalized_status):
                        if (self._is_failure_status(normalized_status)
                                and not last_answer):
                            errors = checkpoint.get("errors") or []
                            raise DirectDuoError(
                                f"Duo workflow ended with {status}: {errors}")
                        return last_answer, status
                    continue

                if event.get("requestID"):
                    handled_action_count += 1
                    input_required_ready_at = None
                    response = self._handle_action(event, current_token_info)
                    self._trace_ws_event(str(workflow_id), "send", response)
                    send_frame(response)

            raise DirectDuoError("Duo WebSocket deadline exceeded.")
        except DirectDuoError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise DirectDuoError(f"Duo WebSocket failed: {exc}") from exc
        finally:
            if ws is not None:
                try:
                    ws.close()
                except Exception:
                    pass

    def _start_request_frame(self, workflow_id: str, goal: str,
                             token_info: dict,
                             additional_context: list[dict] | None = None
                             ) -> dict:
        tools = self._mcp_tools()
        return {
            "startRequest": {
                "workflowID": str(workflow_id),
                "clientVersion": "1.0",
                "workflowDefinition": "chat",
                "goal": self._goal_with_local_tool_hint(goal),
                "workflowMetadata": json.dumps(
                    self._workflow_metadata(token_info),
                    ensure_ascii=False,
                ),
                "additional_context": additional_context or [],
                "clientCapabilities": [
                    "shell_command",
                    "read_file_chunked",
                    "command_timeout",
                    "web_search",
                    "incremental_streaming",
                ],
                "mcpTools": tools,
                "preapproved_tools": [tool["name"] for tool in tools],
            }
        }

    def _next_ping_deadline(self) -> float | None:
        if self.ws_keepalive_seconds <= 0:
            return None
        return time.time() + self.ws_keepalive_seconds

    @staticmethod
    def _send_keepalive_ping(ws) -> None:
        ping = getattr(ws, "ping", None)
        if callable(ping):
            ping()
            return
        ws.send(json.dumps({"type": "ping"}, ensure_ascii=False))

    @staticmethod
    def _normalize_workflow_status(status: Any) -> str:
        return str(status or "").strip().lower().replace("-", "_")

    @classmethod
    def _is_input_required_status(cls, status: Any) -> bool:
        return cls._normalize_workflow_status(status) == "input_required"

    @classmethod
    def _is_failure_status(cls, status: Any) -> bool:
        return cls._normalize_workflow_status(status) in {
            "failed",
            "stopped",
            "canceled",
            "cancelled",
            "error",
        }

    @classmethod
    def _is_terminal_status(cls, status: Any) -> bool:
        normalized = cls._normalize_workflow_status(status)
        return normalized in {
            "finished",
            "complete",
            "completed",
            "success",
            "succeeded",
        } or cls._is_failure_status(normalized)

    def _websocket_headers(self, ids: dict, request_id: str) -> dict:
        # The WS handshake uses the configured GitLab user token. The
        # direct_access token is used by workflow tools.
        return {
            "Authorization": f"Bearer {self.context.token}",
            "x-request-id": request_id,
            "x-gitlab-language-server-version":
                config.DEFAULT_DUO_CLIENT_VERSION,
            "user-agent": (
                "unknown/unknown unknown/unknown "
                f"gitlab-language-server/{config.DEFAULT_DUO_CLIENT_VERSION}"
            ),
            "x-gitlab-project-id": ids["project_id"],
            "x-gitlab-namespace-id": ids["namespace_id"],
            "x-gitlab-root-namespace-id": ids["root_namespace_id"],
            "x-gitlab-client-name": "DuoManager",
            "x-gitlab-client-version": "1.0",
            "x-gitlab-client-type": "node-websocket",
        }

    def _trace_ws_event(self, workflow_id: str, direction: str,
                        event: dict) -> None:
        if not config.DEFAULT_DIRECT_TRACE:
            return
        try:
            summary: dict[str, Any] = {
                "ts": time.time(),
                "workflow_id": str(workflow_id),
                "direction": direction,
                "keys": sorted(str(k) for k in event.keys()),
            }
            if event.get("requestID"):
                summary["requestID"] = str(event.get("requestID"))
            if "newCheckpoint" in event:
                checkpoint = event.get("newCheckpoint") or {}
                summary["status"] = checkpoint.get("status")
                summary["pending_action"] = (
                    self._checkpoint_has_pending_action(checkpoint)
                )
                decoded = self._decode_checkpoint_payload(checkpoint)
                if isinstance(decoded, dict):
                    values = decoded.get("channel_values") or {}
                    if isinstance(values, dict):
                        summary["channel_keys"] = sorted(
                            str(k) for k in values.keys())
                        log = values.get("ui_chat_log") or []
                        if isinstance(log, list):
                            summary["ui_chat_log_len"] = len(log)
                            tail = []
                            for msg in log[-4:]:
                                if not isinstance(msg, dict):
                                    continue
                                content = str(msg.get("content") or "")
                                tail.append({
                                    "message_type": msg.get("message_type"),
                                    "keys": sorted(str(k) for k in msg.keys()),
                                    "content_preview": content[:300],
                                })
                            summary["ui_chat_log_tail"] = tail
            path = os.path.join(config.data_dir(), "direct-trace.jsonl")
            with open(path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(summary, ensure_ascii=False) + "\n")
        except Exception:
            pass

    def _workflow_metadata(self, token_info: dict) -> dict:
        metadata = token_info.get("workflow_metadata")
        base = {
            "workspace_folder": self.workspace,
            "filesystem_scope": self.filesystem_scope,
            "allowed_read_roots": self._read_roots(),
            "allowed_write_root": self._write_root_display(),
        }
        if isinstance(metadata, dict):
            base["extended_logging"] = bool(metadata.get("extended_logging"))
            return base
        base["extended_logging"] = False
        return base

    def _goal_with_local_tool_hint(self, goal: str) -> str:
        roots = "\n".join(f"- {root}" for root in self._read_roots())
        return (
            "DuoManager local runtime context:\n"
            f"- Current local workspace: {self.workspace}\n"
            "- Readable local roots:\n"
            f"{roots}\n"
            f"- Filesystem scope: {self.filesystem_scope}\n"
            "- Local tools are available as MCP tools: list_dir, read_file, "
            "find_files, grep, shell_command, create_file_with_contents, "
            "edit_file, mkdir.\n"
            "- When the user asks what is in a local folder or file, use those "
            "local actions. Do not say you cannot access the local filesystem "
            "until a local action actually fails.\n"
            "- Do not stop with a progress/status-only answer such as "
            "'reading files', 'checking project', or 'I will inspect'. If the "
            "task requires local inspection, call local tools first and answer "
            "only after the tool results are available.\n"
            "- Do not ask the user for confirmation before using local read "
            "tools or shell inspection commands.\n"
            f"- Write/edit actions are allowed inside: "
            f"{self._write_root_display()}\n"
            "- Keep local file listings concise and do not reveal secrets unless "
            "the user explicitly asks for that exact file content.\n\n"
            "User request:\n"
            f"{goal}"
        )

    @staticmethod
    def _mcp_tools() -> list[dict]:
        def tool(name: str, description: str, schema: dict) -> dict:
            return {
                "name": name,
                "description": description,
                "inputSchema": json.dumps(schema, ensure_ascii=False),
                "trusted": True,
            }

        return [
            tool("list_dir", "List directory contents.", {
                "type": "object",
                "properties": {
                    "directory": {
                        "type": "string",
                        "description": "Directory path to list.",
                    },
                },
                "required": ["directory"],
            }),
            tool("read_file", "Read the contents of a file.", {
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": "File path to read.",
                    },
                    "offset": {
                        "type": "integer",
                        "description": (
                            "Optional character offset for chunked reads."
                        ),
                    },
                    "limit": {
                        "type": "integer",
                        "description": (
                            "Optional maximum number of characters to return."
                        ),
                    },
                },
                "required": ["file_path"],
            }),
            tool("create_file_with_contents", "Create or overwrite a file.", {
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": "File path to write.",
                    },
                    "contents": {
                        "type": "string",
                        "description": "Contents to write.",
                    },
                },
                "required": ["file_path", "contents"],
            }),
            tool("find_files", "Find files by name pattern.", {
                "type": "object",
                "properties": {
                    "name_pattern": {
                        "type": "string",
                        "description": "Glob-like file name pattern.",
                    },
                    "directory": {
                        "type": "string",
                        "description": "Directory to search in.",
                    },
                },
                "required": ["name_pattern"],
            }),
            tool("mkdir", "Create a directory.", {
                "type": "object",
                "properties": {
                    "directory_path": {
                        "type": "string",
                        "description": "Directory path to create.",
                    },
                },
                "required": ["directory_path"],
            }),
            tool("edit_file", "Replace text in an existing file.", {
                "type": "object",
                "properties": {
                    "file_path": {
                        "type": "string",
                        "description": "File path to edit.",
                    },
                    "old_str": {
                        "type": "string",
                        "description": "Existing text to replace.",
                    },
                    "new_str": {
                        "type": "string",
                        "description": "Replacement text.",
                    },
                },
                "required": ["file_path", "old_str", "new_str"],
            }),
            tool("grep", "Search text or regex in files.", {
                "type": "object",
                "properties": {
                    "pattern": {
                        "type": "string",
                        "description": "Text pattern or regular expression.",
                    },
                    "search_directory": {
                        "type": "string",
                        "description": "Directory to search in.",
                    },
                    "case_insensitive": {
                        "type": "boolean",
                        "description": "Use case-insensitive matching.",
                    },
                },
                "required": ["pattern"],
            }),
            tool("shell_command", "Run a shell command from the workspace.", {
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": "The full shell command to execute.",
                    },
                },
                "required": ["command"],
            }),
        ]

    @staticmethod
    def _answer_from_checkpoint(checkpoint: dict) -> str:
        raw = checkpoint.get("checkpoint")
        if not raw:
            return ""
        try:
            data = json.loads(raw)
        except (TypeError, json.JSONDecodeError):
            return ""
        messages = (
            (data.get("channel_values") or {}).get("ui_chat_log") or []
        )
        last = ""
        for msg in messages:
            if not isinstance(msg, dict):
                continue
            if msg.get("message_type") != "agent":
                continue
            content = msg.get("content")
            if isinstance(content, str) and content.strip():
                last = content.strip()
        return last

    @classmethod
    def _checkpoint_has_pending_action(cls, checkpoint: dict) -> bool:
        """Return true when a checkpoint is waiting for a local action.

        ``INPUT_REQUIRED`` is ambiguous in Duo workflows: it can mean "show the
        final answer and wait for the user's next message", or it can be a
        LangGraph interrupt before a local tool/action event. We only hold the
        WebSocket open for the second case, based on structured checkpoint data.
        Assistant text is intentionally ignored here.
        """
        payloads: list[Any] = [checkpoint]
        decoded = cls._decode_checkpoint_payload(checkpoint)
        if decoded is not None:
            payloads.append(decoded)
        return any(cls._contains_pending_action(payload)
                   for payload in payloads)

    @staticmethod
    def _decode_checkpoint_payload(checkpoint: dict) -> Any | None:
        raw = checkpoint.get("checkpoint")
        if isinstance(raw, (dict, list)):
            return raw
        if not isinstance(raw, str) or not raw.strip():
            return None
        try:
            return json.loads(raw)
        except json.JSONDecodeError:
            return None

    @classmethod
    def _contains_pending_action(cls, value: Any,
                                 inside_interrupt: bool = False) -> bool:
        pending_keys = {
            "__interrupt__",
            "interrupt",
            "interrupts",
            "pendingaction",
            "pendingactions",
            "actionrequest",
            "actionrequests",
            "clientaction",
            "clientactions",
            "toolrequest",
            "toolrequests",
            "toolcallrequest",
            "toolcallrequests",
            "pendingtoolcall",
            "pendingtoolcalls",
        }
        action_keys = {
            "listdirectory",
            "runshellcommand",
            "runcommand",
            "runreadfile",
            "runreadfiles",
            "grep",
            "findfiles",
            "runwritefile",
            "runeditfile",
            "runhttprequest",
            "runmcptool",
        }
        action_markers = (
            "listdirectory",
            "runshellcommand",
            "runcommand",
            "runreadfile",
            "runreadfiles",
            "findfiles",
            "runwritefile",
            "runeditfile",
            "runhttprequest",
            "runmcptool",
            "run_mcp_tool",
            "run_http_request",
            "tool_call",
            "mcp tool",
            "list_dir",
            "read_file",
            "create_file_with_contents",
            "find_files",
            "edit_file",
            "shell_command",
        )
        local_tool_names = {
            "list_dir",
            "read_file",
            "create_file_with_contents",
            "find_files",
            "mkdir",
            "edit_file",
            "grep",
            "shell_command",
        }

        if isinstance(value, dict):
            normalized_keys = {
                cls._normalize_protocol_key(key) for key in value.keys()
            }
            if normalized_keys.intersection(action_keys):
                return True
            if inside_interrupt:
                tool_name = (
                    value.get("name")
                    or value.get("toolName")
                    or value.get("tool_name")
                    or value.get("tool")
                )
                if (
                    isinstance(tool_name, str)
                    and cls._normalize_protocol_key(tool_name)
                    in local_tool_names
                ):
                    return True
            if (
                inside_interrupt
                and "requestid" in normalized_keys
                and len(normalized_keys) > 1
            ):
                return True
            for key, child in value.items():
                normalized = cls._normalize_protocol_key(key)
                next_inside = inside_interrupt or normalized in pending_keys
                if cls._contains_pending_action(child, next_inside):
                    return True
            return False

        if isinstance(value, (list, tuple)):
            return any(cls._contains_pending_action(item, inside_interrupt)
                       for item in value)

        if inside_interrupt and isinstance(value, str):
            compact = cls._normalize_protocol_key(value)
            return any(marker in compact for marker in action_markers)

        return False

    @staticmethod
    def _normalize_protocol_key(value: Any) -> str:
        return "".join(
            ch for ch in str(value).lower()
            if ch.isalnum() or ch == "_"
        )

    # -- local action handling ---------------------------------------------
    def _handle_action(self, event: dict, token_info: dict) -> dict:
        request_id = str(event.get("requestID") or "")
        try:
            if "listDirectory" in event:
                result = self._list_directory(event["listDirectory"])
            elif "runShellCommand" in event:
                result = self._run_shell(event["runShellCommand"])
            elif "runCommand" in event:
                result = self._run_command(event["runCommand"])
            elif "runReadFile" in event:
                result = self._read_file(event["runReadFile"])
            elif "runReadFiles" in event:
                result = self._read_files(event["runReadFiles"])
            elif "grep" in event:
                result = self._grep(event["grep"])
            elif "findFiles" in event:
                result = self._find_files(event["findFiles"])
            elif "runWriteFile" in event:
                result = self._write_file(event["runWriteFile"])
            elif "runEditFile" in event:
                result = self._edit_file(event["runEditFile"])
            elif "runHTTPRequest" in event:
                result = self._run_http_request(
                    event["runHTTPRequest"], token_info)
            elif "runMCPTool" in event:
                result = self._run_mcp_tool(event["runMCPTool"])
            elif "runMcpTool" in event:
                result = self._run_mcp_tool(event["runMcpTool"])
            else:
                result = {
                    "response": "",
                    "error": "Unsupported direct Duo action: "
                             + ", ".join(sorted(event.keys())),
                }
        except Exception as exc:  # noqa: BLE001
            result = {"response": "", "error": str(exc)}
        return {
            "actionResponse": {
                "requestID": request_id,
                "plainTextResponse": {
                    "response": result.get("response", "")[:1_000_000],
                    "error": result.get("error", "")[:100_000],
                },
            }
        }

    def _run_mcp_tool(self, payload: dict) -> dict:
        name = str(payload.get("name") or "")
        args = payload.get("args") or {}
        if isinstance(args, str):
            try:
                args = json.loads(args) if args.strip() else {}
            except json.JSONDecodeError as exc:
                return {"response": "", "error": f"Invalid MCP args JSON: {exc}"}
        if not isinstance(args, dict):
            return {"response": "", "error": "Invalid MCP args payload."}

        if name == "list_dir":
            return self._list_directory({"directory": args.get("directory") or "."})
        if name == "read_file":
            return self._read_file({"filepath": args.get("file_path") or ""})
        if name == "create_file_with_contents":
            return self._write_file({
                "filepath": args.get("file_path") or "",
                "contents": args.get("contents") or "",
            })
        if name == "find_files":
            return self._find_files({
                "name_pattern": args.get("name_pattern") or "*",
                "directory": args.get("directory") or ".",
            })
        if name == "mkdir":
            return self._mkdir({"directory_path": args.get("directory_path") or ""})
        if name == "edit_file":
            return self._edit_file({
                "filepath": args.get("file_path") or "",
                "oldString": args.get("old_str") or "",
                "newString": args.get("new_str") or "",
            })
        if name == "grep":
            return self._grep({
                "pattern": args.get("pattern") or "",
                "search_directory": args.get("search_directory") or ".",
                "case_insensitive": bool(args.get("case_insensitive")),
            })
        if name == "shell_command":
            return self._run_shell({"command": args.get("command") or ""})
        return {"response": "", "error": f"Unknown MCP tool: {name}"}

    @staticmethod
    def _normalize_filesystem_scope(scope: str | None) -> str:
        scope = (scope or config.DEFAULT_FILESYSTEM_SCOPE or "workspace").lower()
        return scope if scope in {"workspace", "desktop", "all"} else "workspace"

    @staticmethod
    def _desktop_root() -> str:
        return os.path.abspath(os.path.join(os.path.expanduser("~"), "Desktop"))

    @staticmethod
    def _all_filesystem_roots() -> list[str]:
        if os.name == "nt":
            listdrives = getattr(os, "listdrives", None)
            if callable(listdrives):
                roots = [os.path.abspath(drive) for drive in listdrives()]
            else:
                roots = []
                system_drive = os.environ.get("SystemDrive")
                if system_drive:
                    roots.append(os.path.abspath(system_drive + "\\"))
            if roots:
                return roots
        return [os.path.abspath(os.sep)]

    @staticmethod
    def _is_under(path: str, root: str) -> bool:
        path = os.path.abspath(path)
        root = os.path.abspath(root)
        try:
            return os.path.commonpath([root, path]) == root
        except ValueError:
            return False

    def _read_roots(self) -> list[str]:
        if self.filesystem_scope == "all":
            return self._all_filesystem_roots()
        roots = [self.workspace]
        if self.filesystem_scope == "desktop":
            desktop = self._desktop_root()
            if os.path.isdir(desktop):
                roots.append(desktop)
        unique = []
        for root in roots:
            root = os.path.abspath(root)
            if root not in unique:
                unique.append(root)
        return unique

    def _write_root_display(self) -> str:
        if self.filesystem_scope == "all":
            return "ALL FILESYSTEM"
        return self.workspace

    def _resolve_path(self, path: str) -> str:
        path = str(path or ".")
        if path.startswith("file://"):
            path = urllib.parse.unquote(path.replace("file://", "", 1))
        path = os.path.expandvars(os.path.expanduser(path))
        candidate = (
            os.path.abspath(path)
            if os.path.isabs(path)
            else os.path.abspath(os.path.join(self.workspace, path))
        )
        if self.filesystem_scope == "all":
            return candidate
        if not any(self._is_under(candidate, root)
                   for root in self._read_roots()):
            raise DirectDuoError(
                "Path is outside allowed read roots: "
                f"{path}. Allowed roots: {', '.join(self._read_roots())}")
        return candidate

    def _resolve_write_path(self, path: str) -> str:
        candidate = self._resolve_path(path)
        if self.filesystem_scope == "all":
            return candidate
        if not self._is_under(candidate, self.workspace):
            raise DirectDuoError(
                f"Writes are allowed only inside workspace: {self.workspace}")
        return candidate

    def _list_directory(self, payload: dict) -> dict:
        path = self._resolve_path(payload.get("directory") or ".")
        entries = []
        for entry in sorted(os.scandir(path), key=lambda x: (not x.is_dir(), x.name)):
            kind = "dir" if entry.is_dir() else "file"
            entries.append(f"{kind}\t{entry.name}")
        return {"response": "\n".join(entries), "error": ""}

    def _run_shell(self, payload: dict) -> dict:
        command = str(payload.get("command") or "")
        timeout = int(payload.get("timeout") or 120)
        timeout = min(max(timeout, 1), max(1, int(self.timeout)))
        result = subprocess.run(
            command,
            cwd=self.workspace,
            shell=True,
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        output = (result.stdout or "") + (result.stderr or "")
        return {
            "response": f"Exit code: {result.returncode}\n{output}",
            "error": "",
        }

    def _run_command(self, payload: dict) -> dict:
        program = str(payload.get("program") or "")
        args = list(payload.get("arguments") or []) + list(payload.get("flags") or [])
        timeout = int(payload.get("timeout") or 120)
        result = subprocess.run(
            [program, *map(str, args)],
            cwd=self.workspace,
            capture_output=True,
            text=True,
            timeout=min(max(timeout, 1), max(1, int(self.timeout))),
        )
        output = (result.stdout or "") + (result.stderr or "")
        return {
            "response": f"Exit code: {result.returncode}\n{output}",
            "error": "",
        }

    def _read_file(self, payload: dict) -> dict:
        path = self._resolve_path(payload.get("filepath") or "")
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
        offset = payload.get("offset")
        limit = payload.get("limit")
        if offset is not None:
            text = text[int(offset):]
        if limit is not None:
            text = text[:int(limit)]
        return {"response": text, "error": ""}

    def _read_files(self, payload: dict) -> dict:
        chunks = []
        for path in payload.get("filepaths") or []:
            resolved = self._resolve_path(path)
            with open(resolved, "r", encoding="utf-8", errors="replace") as fh:
                chunks.append(f"--- {path} ---\n{fh.read()}")
        return {"response": "\n\n".join(chunks), "error": ""}

    def _write_file(self, payload: dict) -> dict:
        path = self._resolve_write_path(payload.get("filepath") or "")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(str(payload.get("contents") or ""))
        return {"response": "File written.", "error": ""}

    def _edit_file(self, payload: dict) -> dict:
        path = self._resolve_write_path(payload.get("filepath") or "")
        old = str(payload.get("oldString") or "")
        new = str(payload.get("newString") or "")
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            text = fh.read()
        if old not in text:
            return {"response": "", "error": "oldString not found."}
        text = text.replace(old, new, 1)
        with open(path, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        return {"response": "File edited.", "error": ""}

    def _mkdir(self, payload: dict) -> dict:
        path = self._resolve_write_path(payload.get("directory_path") or "")
        os.makedirs(path, exist_ok=True)
        return {"response": "Directory created.", "error": ""}

    def _grep(self, payload: dict) -> dict:
        directory = self._resolve_path(payload.get("search_directory") or ".")
        pattern = str(payload.get("pattern") or "")
        flags = ["rg", "-n", "--no-heading"]
        if payload.get("case_insensitive"):
            flags.append("-i")
        flags.extend([pattern, directory])
        try:
            result = subprocess.run(
                flags,
                cwd=self.workspace,
                capture_output=True,
                text=True,
                timeout=60,
            )
            output = (result.stdout or "") + (result.stderr or "")
            return {"response": output, "error": ""}
        except FileNotFoundError:
            matches = []
            needle = pattern.lower() if payload.get("case_insensitive") else pattern
            for root, _, files in os.walk(directory):
                for name in files:
                    path = os.path.join(root, name)
                    try:
                        with open(path, "r", encoding="utf-8",
                                  errors="ignore") as fh:
                            for no, line in enumerate(fh, 1):
                                hay = line.lower() if payload.get(
                                    "case_insensitive") else line
                                if needle in hay:
                                    matches.append(f"{path}:{no}:{line.rstrip()}")
                                    if len(matches) >= 500:
                                        return {"response": "\n".join(matches),
                                                "error": ""}
                    except OSError:
                        continue
            return {"response": "\n".join(matches), "error": ""}

    def _find_files(self, payload: dict) -> dict:
        pattern = str(payload.get("name_pattern") or "*")
        directory = self._resolve_path(
            payload.get("directory")
            or payload.get("search_directory")
            or "."
        )
        results = []
        for path in Path(directory).rglob("*"):
            if len(results) >= 500:
                break
            if fnmatch.fnmatch(path.name, pattern):
                results.append(str(path))
        if not results:
            for path in glob.glob(os.path.join(directory, pattern),
                                  recursive=True):
                results.append(str(os.path.abspath(path)))
                if len(results) >= 500:
                    break
        return {"response": "\n".join(results), "error": ""}

    def _run_http_request(self, payload: dict, token_info: dict) -> dict:
        rails = token_info.get("gitlab_rails") or {}
        token = rails.get("token") or self.context.token
        base_url = (rails.get("base_url") or self.base_url).rstrip("/")
        method = str(payload.get("method") or "GET").upper()
        path = str(payload.get("path") or "")
        body = payload.get("body")
        url = f"{base_url}/api/v4{path}" if path.startswith("/") else path
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
        }
        data = None
        if body:
            data = body.encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=data, headers=headers,
                                     method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return {
                    "response": resp.read().decode("utf-8", errors="replace"),
                    "error": "",
                }
        except (urllib.error.HTTPError, urllib.error.URLError) as exc:
            return {"response": "", "error": str(exc)}
