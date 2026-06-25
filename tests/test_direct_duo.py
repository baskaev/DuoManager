import json
import os
import sys
import tempfile
import time
import types
import unittest
from unittest import mock

from duomanager import config
from duomanager.direct_duo import (
    DirectDuoClient,
    DirectDuoContext,
    DirectDuoError,
)


class RecordingDirectClient(DirectDuoClient):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.requests = []

    def _request_json(self, method, path, body=None):
        self.requests.append((method, path, body))
        if path.endswith("/workflows"):
            return {"id": 12345}
        return {
            "workflow_metadata": {"extended_logging": True},
            "gitlab_rails": {"token": "rails-token", "base_url": self.base_url},
            "duo_workflow_service": {"token": "workflow-token"},
        }


class FakeWebSocketTimeout(Exception):
    pass


class FakeWebSocket:
    def __init__(self, events):
        self.events = list(events)
        self.sent = []
        self.timeout = 0.01
        self.closed = False
        self.ping_count = 0

    def send(self, raw):
        self.sent.append(json.loads(raw))

    def ping(self):
        self.ping_count += 1

    def recv(self):
        while self.events:
            event = self.events[0]
            if isinstance(event, (int, float)):
                delay = float(event)
                timeout = float(self.timeout or 0.01)
                if delay > timeout:
                    self.events[0] = delay - timeout
                    time.sleep(min(timeout, 0.02))
                    raise FakeWebSocketTimeout()
                self.events.pop(0)
                time.sleep(min(delay, 0.02))
                continue
            event = self.events.pop(0)
            if isinstance(event, Exception):
                raise event
            if event is None:
                return ""
            return json.dumps(event)
        time.sleep(min(float(self.timeout or 0.01), 0.02))
        raise FakeWebSocketTimeout()

    def settimeout(self, timeout):
        self.timeout = timeout

    def close(self):
        self.closed = True


class TestDirectDuo(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.ctx = DirectDuoContext(
            token="glpat-secret",
            auth_type="pat",
            group_path="team/group",
            project_slug="project",
            base_url="https://gitlab.example",
        )
        self.client = RecordingDirectClient(
            self.ctx,
            self.tmp,
            timeout=10,
            input_required_settle_seconds=0.01,
            ws_keepalive_seconds=0,
            ws_reconnect_attempts=2,
            ws_reconnect_backoff_seconds=0.01,
        )

    @staticmethod
    def _checkpoint(status, answer, pending_action=None):
        channel_values = {
            "ui_chat_log": [
                {"message_type": "agent", "content": answer},
            ],
        }
        if pending_action is not None:
            channel_values["__interrupt__"] = [pending_action]
        return {
            "newCheckpoint": {
                "status": status,
                "checkpoint": json.dumps({
                    "channel_values": channel_values,
                }),
            },
        }

    def _run_with_fake_websocket(self, fake_ws):
        result, _calls = self._run_with_fake_websockets([fake_ws])
        return result

    def _run_with_fake_websockets(self, fake_websockets, client=None):
        fake_websockets = list(fake_websockets)
        calls = []

        def create_connection(*args, **kwargs):
            calls.append((args, kwargs))
            if not fake_websockets:
                raise RuntimeError("no more fake WebSockets")
            return fake_websockets.pop(0)

        module = types.SimpleNamespace(
            WebSocketTimeoutException=FakeWebSocketTimeout,
            create_connection=create_connection,
        )
        ids = {
            "project_full_path": "team/group/project",
            "project_id": "222",
            "namespace_id": "333",
            "root_namespace_id": "111",
        }
        with mock.patch.dict(sys.modules, {"websocket": module}):
            result = (client or self.client)._run_websocket(
                ws_url="wss://gitlab.example/ws",
                ids=ids,
                workflow_id="12345",
                model="claude_opus_4_8",
                goal="list files",
                token_info={},
            )
        return result, calls

    def test_create_workflow_body_matches_gitlab_api_shape(self):
        workflow_id = self.client._create_workflow({
            "project_full_path": "team/group/project",
        }, "hello")

        self.assertEqual(workflow_id, "12345")
        method, path, body = self.client.requests[-1]
        self.assertEqual(method, "POST")
        self.assertEqual(path, "/ai/duo_workflows/workflows")
        self.assertEqual(body["project_id"], "team/group/project")
        self.assertEqual(body["goal"], "hello")
        self.assertEqual(body["workflow_definition"], "chat")
        self.assertEqual(body["agent_privileges"], [1, 2, 3, 4, 6, 5])
        self.assertEqual(body["environment"], "ide")
        self.assertIs(body["allow_agent_to_request_user"], False)

    def test_direct_access_body_uses_root_namespace_and_project_path(self):
        self.client._direct_access({
            "root_namespace_id": "111",
            "project_full_path": "team/group/project",
        })

        method, path, body = self.client.requests[-1]
        self.assertEqual(method, "POST")
        self.assertEqual(path, "/ai/duo_workflows/direct_access")
        self.assertEqual(body["workflow_definition"], "chat")
        self.assertEqual(body["root_namespace_id"], "111")
        self.assertEqual(body["project_id"], "team/group/project")

    def test_direct_run_spools_long_goal_before_workflow_create(self):
        fake_ws = FakeWebSocket([
            self._checkpoint("INPUT_REQUIRED", "ok"),
        ])
        module = types.SimpleNamespace(
            WebSocketTimeoutException=FakeWebSocketTimeout,
            create_connection=lambda *args, **kwargs: fake_ws,
        )
        self.client._resolve_ids = lambda: {
            "project_full_path": "team/group/project",
            "project_id": "222",
            "namespace_id": "333",
            "root_namespace_id": "111",
        }
        long_goal = "hello " * 3000

        with mock.patch.dict(sys.modules, {"websocket": module}):
            result = self.client.run("claude_opus_4_8", long_goal)

        self.assertEqual(result.answer, "ok")
        workflow_body = self.client.requests[0][2]
        self.assertLess(len(workflow_body["goal"]), 1000)
        self.assertNotIn(long_goal.strip(), workflow_body["goal"])
        goal_paths = [
            line for line in workflow_body["goal"].splitlines()
            if os.path.exists(line)
        ]
        self.assertEqual(len(goal_paths), 1)
        goal_path = goal_paths[0]
        self.assertTrue(os.path.exists(goal_path))
        with open(goal_path, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), long_goal)
        context_item = workflow_body["additional_context"][0]
        self.assertEqual(
            context_item["Category"], "duomanager_user_request")
        context_payload = json.loads(context_item["Content"])
        self.assertEqual(context_payload["text"], long_goal)
        start_goal = fake_ws.sent[0]["startRequest"]["goal"]
        self.assertIn(goal_path, start_goal)
        self.assertNotIn(long_goal.strip(), start_goal)
        start_context = fake_ws.sent[0]["startRequest"]["additional_context"]
        self.assertEqual(
            json.loads(start_context[0]["Content"])["text"],
            long_goal,
        )

    def test_websocket_url_uses_numeric_ids_and_model(self):
        url = self.client._websocket_url({
            "project_id": "222",
            "namespace_id": "333",
            "root_namespace_id": "111",
        }, "claude_opus_4_8")

        self.assertTrue(url.startswith(
            "wss://gitlab.example/api/v4/ai/duo_workflows/ws?"))
        self.assertIn("project_id=222", url)
        self.assertIn("namespace_id=333", url)
        self.assertIn("root_namespace_id=111", url)
        self.assertIn("user_selected_model_identifier=claude_opus_4_8", url)
        self.assertIn("workflow_definition=chat", url)

    def test_answer_from_checkpoint_returns_last_agent_message(self):
        checkpoint = {
            "checkpoint": json.dumps({
                "channel_values": {
                    "ui_chat_log": [
                        {"message_type": "user", "content": "hi"},
                        {"message_type": "agent", "content": "first"},
                        {"message_type": "agent", "content": "second"},
                    ]
                }
            })
        }

        self.assertEqual(
            DirectDuoClient._answer_from_checkpoint(checkpoint),
            "second",
        )

    def test_websocket_waits_for_tool_result_after_input_required(self):
        with open(os.path.join(self.tmp, "after-tool.txt"), "w",
                  encoding="utf-8") as fh:
            fh.write("hello")
        fake_ws = FakeWebSocket([
            self._checkpoint(
                "INPUT_REQUIRED",
                "intermediate checkpoint",
                {"runMCPTool": {"name": "list_dir"}},
            ),
            {
                "requestID": "tool-1",
                "runMCPTool": {
                    "name": "list_dir",
                    "args": json.dumps({"directory": "."}),
                },
            },
            self._checkpoint("INPUT_REQUIRED", "- after-tool.txt"),
        ])

        answer, status = self._run_with_fake_websocket(fake_ws)

        self.assertEqual(status, "INPUT_REQUIRED")
        self.assertEqual(answer, "- after-tool.txt")
        self.assertIn("startRequest", fake_ws.sent[0])
        self.assertEqual(
            fake_ws.sent[1]["actionResponse"]["requestID"],
            "tool-1",
        )
        self.assertIn(
            "after-tool.txt",
            fake_ws.sent[1]["actionResponse"]["plainTextResponse"]["response"],
        )

    def test_websocket_waits_for_structured_pending_action(self):
        with open(os.path.join(self.tmp, "late-tool.txt"), "w",
                  encoding="utf-8") as fh:
            fh.write("hello")
        fake_ws = FakeWebSocket([
            self._checkpoint(
                "INPUT_REQUIRED",
                "intermediate checkpoint",
                {"runMCPTool": {"name": "list_dir"}},
            ),
            {
                "requestID": "tool-late",
                "runMCPTool": {
                    "name": "list_dir",
                    "args": json.dumps({"directory": "."}),
                },
            },
            self._checkpoint("INPUT_REQUIRED", "- late-tool.txt"),
        ])

        answer, status = self._run_with_fake_websocket(fake_ws)

        self.assertEqual(status, "INPUT_REQUIRED")
        self.assertEqual(answer, "- late-tool.txt")
        self.assertEqual(
            fake_ws.sent[1]["actionResponse"]["requestID"],
            "tool-late",
        )

    def test_websocket_waits_briefly_before_simple_input_required_final(self):
        fake_ws = FakeWebSocket([
            self._checkpoint("INPUT_REQUIRED", "plain answer"),
        ])

        answer, status = self._run_with_fake_websocket(fake_ws)

        self.assertEqual(status, "INPUT_REQUIRED")
        self.assertEqual(answer, "plain answer")

    def test_websocket_returns_final_input_required_after_tool_action(self):
        fake_ws = FakeWebSocket([
            {
                "requestID": "write-file",
                "runWriteFile": {
                    "filepath": "probe.txt",
                    "contents": "OK",
                },
            },
            self._checkpoint("RUNNING", "done"),
            self._checkpoint("INPUT_REQUIRED", "done"),
            self._checkpoint("RUNNING", "duplicate noise"),
            RuntimeError("connection lost"),
        ])

        answer, status = self._run_with_fake_websocket(fake_ws)

        self.assertEqual(status, "INPUT_REQUIRED")
        self.assertEqual(answer, "done")
        self.assertEqual(
            fake_ws.sent[1]["actionResponse"]["requestID"],
            "write-file",
        )

    def test_websocket_does_not_return_progress_before_late_action_event(self):
        with open(os.path.join(self.tmp, "late-action.txt"), "w",
                  encoding="utf-8") as fh:
            fh.write("hello")
        fake_ws = FakeWebSocket([
            self._checkpoint(
                "INPUT_REQUIRED",
                "This project uses Expo. Reading key files.",
            ),
            {
                "requestID": "tool-after-progress",
                "runMCPTool": {
                    "name": "list_dir",
                    "args": json.dumps({"directory": "."}),
                },
            },
            self._checkpoint("INPUT_REQUIRED", "- late-action.txt"),
        ])

        answer, status = self._run_with_fake_websocket(fake_ws)

        self.assertEqual(status, "INPUT_REQUIRED")
        self.assertEqual(answer, "- late-action.txt")
        self.assertEqual(
            fake_ws.sent[1]["actionResponse"]["requestID"],
            "tool-after-progress",
        )

    def test_websocket_receive_error_does_not_return_progress_candidate(self):
        fake_ws = FakeWebSocket([
            self._checkpoint(
                "INPUT_REQUIRED",
                "This project uses Expo. Reading key files.",
            ),
            RuntimeError("connection lost"),
        ])

        with self.assertRaises(DirectDuoError):
            self._run_with_fake_websocket(fake_ws)

    def test_websocket_reconnects_to_same_workflow_after_drop(self):
        fake_first = FakeWebSocket([
            self._checkpoint("RUNNING", "partial answer"),
            RuntimeError("connection lost"),
        ])
        fake_second = FakeWebSocket([
            self._checkpoint("INPUT_REQUIRED", "full final answer"),
        ])

        (answer, status), calls = self._run_with_fake_websockets(
            [fake_first, fake_second])

        self.assertEqual(status, "INPUT_REQUIRED")
        self.assertEqual(answer, "full final answer")
        self.assertEqual(len(calls), 2)
        self.assertTrue(fake_first.closed)
        self.assertEqual(
            fake_first.sent[0]["startRequest"]["workflowID"],
            "12345",
        )
        self.assertEqual(
            fake_second.sent[0]["startRequest"]["workflowID"],
            "12345",
        )
        self.assertTrue(any(
            path == "/ai/duo_workflows/direct_access"
            for _method, path, _body in self.client.requests
        ))

    def test_websocket_ignores_empty_frames_without_reconnect(self):
        fake_ws = FakeWebSocket([
            None,
            self._checkpoint("INPUT_REQUIRED", "answer after empty frame"),
        ])

        (answer, status), calls = self._run_with_fake_websockets([fake_ws])

        self.assertEqual(status, "INPUT_REQUIRED")
        self.assertEqual(answer, "answer after empty frame")
        self.assertEqual(len(calls), 1)

    def test_websocket_reconnect_preserves_candidate_before_late_tool(self):
        with open(os.path.join(self.tmp, "after-reconnect.txt"), "w",
                  encoding="utf-8") as fh:
            fh.write("hello")
        fake_first = FakeWebSocket([
            self._checkpoint(
                "INPUT_REQUIRED",
                "This project uses Expo. Reading key files.",
            ),
            RuntimeError("connection lost"),
        ])
        fake_second = FakeWebSocket([
            {
                "requestID": "late-tool-after-reconnect",
                "runMCPTool": {
                    "name": "list_dir",
                    "args": json.dumps({"directory": "."}),
                },
            },
            self._checkpoint("INPUT_REQUIRED", "- after-reconnect.txt"),
        ])

        (answer, status), calls = self._run_with_fake_websockets(
            [fake_first, fake_second])

        self.assertEqual(status, "INPUT_REQUIRED")
        self.assertEqual(answer, "- after-reconnect.txt")
        self.assertEqual(len(calls), 2)
        self.assertEqual(
            fake_second.sent[1]["actionResponse"]["requestID"],
            "late-tool-after-reconnect",
        )
        self.assertIn(
            "after-reconnect.txt",
            fake_second.sent[1]["actionResponse"]["plainTextResponse"][
                "response"
            ],
        )

    def test_websocket_sends_keepalive_ping_while_waiting(self):
        client = RecordingDirectClient(
            self.ctx,
            self.tmp,
            timeout=10,
            input_required_settle_seconds=0.01,
            ws_keepalive_seconds=0.01,
            ws_reconnect_attempts=0,
        )
        fake_ws = FakeWebSocket([
            0.03,
            self._checkpoint("INPUT_REQUIRED", "ready after ping"),
        ])

        (answer, status), _calls = self._run_with_fake_websockets(
            [fake_ws], client=client)

        self.assertEqual(status, "INPUT_REQUIRED")
        self.assertEqual(answer, "ready after ping")
        self.assertGreater(fake_ws.ping_count, 0)

    def test_start_request_is_autonomous_for_local_tools(self):
        fake_ws = FakeWebSocket([
            self._checkpoint("INPUT_REQUIRED", "plain answer"),
        ])

        self._run_with_fake_websocket(fake_ws)

        start = fake_ws.sent[0]["startRequest"]
        self.assertNotIn("tool_call_approval", start["clientCapabilities"])
        self.assertNotIn(
            "tool_call_pattern_approval",
            start["clientCapabilities"],
        )
        self.assertIn("preapproved_tools", start)
        self.assertIn("mcpTools", start)
        self.assertNotIn("mcp_tools", start)
        self.assertIn(
            "list_dir",
            [tool["name"] for tool in start["mcpTools"]],
        )
        self.assertIn(
            "Do not stop with a progress/status-only answer",
            start["goal"],
        )

    def test_websocket_recv_timeout_does_not_abort_before_deadline(self):
        fake_ws = FakeWebSocket([
            31,
            self._checkpoint("INPUT_REQUIRED", "eventually ready"),
        ])

        answer, status = self._run_with_fake_websocket(fake_ws)

        self.assertEqual(status, "INPUT_REQUIRED")
        self.assertEqual(answer, "eventually ready")

    def test_checkpoint_pending_action_detection_ignores_answer_text(self):
        plain = self._checkpoint(
            "INPUT_REQUIRED",
            "Смотрю содержимое папки и сейчас вернусь.",
        )["newCheckpoint"]
        pending = self._checkpoint(
            "INPUT_REQUIRED",
            "ordinary words",
            {"requestID": "abc", "runReadFile": {"filepath": "a.txt"}},
        )["newCheckpoint"]

        self.assertFalse(
            DirectDuoClient._checkpoint_has_pending_action(plain))
        self.assertTrue(
            DirectDuoClient._checkpoint_has_pending_action(pending))

    def test_checkpoint_pending_action_detects_mcp_name_args_shape(self):
        checkpoint = self._checkpoint(
            "INPUT_REQUIRED",
            "ordinary words",
            {"name": "read_file", "args": {"file_path": "README.md"}},
        )["newCheckpoint"]

        self.assertTrue(
            DirectDuoClient._checkpoint_has_pending_action(checkpoint))

    def test_action_response_for_list_directory(self):
        with open(os.path.join(self.tmp, "a.txt"), "w", encoding="utf-8") as fh:
            fh.write("hello")

        response = self.client._handle_action(
            {"requestID": "req-1", "listDirectory": {"directory": "."}},
            token_info={},
        )

        action = response["actionResponse"]
        self.assertEqual(action["requestID"], "req-1")
        self.assertIn("a.txt", action["plainTextResponse"]["response"])

    def test_action_response_for_mcp_list_dir(self):
        with open(os.path.join(self.tmp, "mcp.txt"), "w", encoding="utf-8") as fh:
            fh.write("hello")

        response = self.client._handle_action(
            {
                "requestID": "req-2",
                "runMCPTool": {
                    "name": "list_dir",
                    "args": json.dumps({"directory": "."}),
                },
            },
            token_info={},
        )

        action = response["actionResponse"]
        self.assertEqual(action["requestID"], "req-2")
        self.assertIn("mcp.txt", action["plainTextResponse"]["response"])

    def test_mcp_tools_use_protocol_schema_field(self):
        tools = self.client._mcp_tools()
        by_name = {tool["name"]: tool for tool in tools}

        self.assertIn("list_dir", by_name)
        self.assertIn("read_file", by_name)
        self.assertIn("inputSchema", by_name["list_dir"])
        self.assertNotIn("input_schema", by_name["list_dir"])
        self.assertEqual(
            json.loads(by_name["list_dir"]["inputSchema"])["required"],
            ["directory"],
        )
        read_schema = json.loads(by_name["read_file"]["inputSchema"])
        self.assertIn("offset", read_schema["properties"])
        self.assertIn("limit", read_schema["properties"])

    def test_path_outside_workspace_is_rejected(self):
        with self.assertRaises(DirectDuoError):
            self.client._resolve_path("..")

    def test_desktop_scope_allows_reading_desktop(self):
        desktop = tempfile.mkdtemp()
        outside_file = os.path.join(desktop, "note.txt")
        with open(outside_file, "w", encoding="utf-8") as fh:
            fh.write("desktop data")
        client = RecordingDirectClient(
            self.ctx, self.tmp, timeout=10, filesystem_scope="desktop")
        client._desktop_root = lambda: desktop

        resolved = client._resolve_path(outside_file)

        self.assertEqual(resolved, os.path.abspath(outside_file))

    def test_desktop_scope_still_rejects_writes_outside_workspace(self):
        desktop = tempfile.mkdtemp()
        outside_file = os.path.join(desktop, "note.txt")
        client = RecordingDirectClient(
            self.ctx, self.tmp, timeout=10, filesystem_scope="desktop")
        client._desktop_root = lambda: desktop

        with self.assertRaises(DirectDuoError):
            client._resolve_write_path(outside_file)

    def test_all_scope_allows_reading_and_writing_outside_workspace(self):
        outside = tempfile.mkdtemp()
        outside_file = os.path.join(outside, "note.txt")
        with open(outside_file, "w", encoding="utf-8") as fh:
            fh.write("outside data")
        target_file = os.path.join(outside, "created.txt")
        client = RecordingDirectClient(
            self.ctx, self.tmp, timeout=10, filesystem_scope="all")

        self.assertEqual(
            client._resolve_path(outside_file),
            os.path.abspath(outside_file),
        )
        self.assertEqual(
            client._resolve_write_path(target_file),
            os.path.abspath(target_file),
        )
        result = client._write_file({
            "filepath": target_file,
            "contents": "created outside workspace",
        })

        self.assertEqual(result["error"], "")
        with open(target_file, "r", encoding="utf-8") as fh:
            self.assertEqual(fh.read(), "created outside workspace")

    def test_local_tool_hint_mentions_workspace_and_actions(self):
        hint = self.client._goal_with_local_tool_hint("what files exist?")

        self.assertIn(self.tmp, hint)
        self.assertIn("list_dir", hint)
        self.assertIn("read_file", hint)
        self.assertIn("User request:", hint)

    def test_workflow_metadata_includes_filesystem_roots(self):
        metadata = self.client._workflow_metadata({
            "workflow_metadata": {"extended_logging": True},
        })

        self.assertTrue(metadata["extended_logging"])
        self.assertEqual(metadata["filesystem_scope"], "workspace")
        self.assertEqual(metadata["allowed_write_root"], os.path.abspath(self.tmp))
        self.assertIn(os.path.abspath(self.tmp), metadata["allowed_read_roots"])


if __name__ == "__main__":
    unittest.main()
