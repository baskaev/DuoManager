import os
import tempfile
import unittest

from duomanager import config
from duomanager import service as service_module
from duomanager.runner import ContextSpec
from duomanager.security import TokenVault
from duomanager.service import Service
from duomanager.storage import Storage


class TestDuoApi(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.storage = Storage(
            os.path.join(self.tmp, "duoapi.sqlite3"),
            vault=TokenVault(allow_dev_fallback=True),
        )
        self.service = Service(self.storage, base_url="https://gitlab.example")
        self.service.set_workspace(self.tmp)
        self.account_id = self.storage.add_account(
            "alice", "glpat-VERYSECRETTOKEN", gitlab_user_id=1)
        self.storage.add_context(self.account_id, "team/group", "project")

    def tearDown(self):
        self.storage.close()

    def _with_fake_direct(self, fake_direct, callback):
        original_backend = config.DEFAULT_DUO_BACKEND
        original_direct = service_module.run_duo_direct
        try:
            config.DEFAULT_DUO_BACKEND = "direct"
            service_module.run_duo_direct = fake_direct
            return callback()
        finally:
            config.DEFAULT_DUO_BACKEND = original_backend
            service_module.run_duo_direct = original_direct

    def test_chat_completion_runs_direct_gitlab_api(self):
        direct_calls = []

        def fake_direct(*args, **kwargs):
            direct_calls.append((args, kwargs))
            return True, '{"content":"Hello from Duo"}', ""

        def run():
            return self.service.chat_completion(
                {"model": "claude_opus_4_8",
                 "messages": [{"role": "user", "content": "Say hi"}]},
            )

        resp = self._with_fake_direct(fake_direct, run)

        self.assertEqual(resp["object"], "chat.completion")
        self.assertEqual(resp["choices"][0]["message"]["content"],
                         "Hello from Duo")
        self.assertEqual(len(direct_calls), 1)
        self.assertEqual(direct_calls[0][0][1], "claude_opus_4_8")
        self.assertIn("Say hi", direct_calls[0][0][2])

    def test_chat_completion_logs_masked_token(self):
        def fake_direct(*args, **kwargs):
            return True, '{"content":"ok"}', ""

        def run():
            return self.service.chat_completion(
                {"messages": [{"role": "user", "content": "hi"}]},
            )

        self._with_fake_direct(fake_direct, run)

        logs = "\n".join(row["message"] for row in self.storage.list_logs())
        self.assertNotIn("VERYSECRETTOKEN", logs)
        self.assertIn("GitLab Duo workflow API", logs)

    def test_anthropic_message_sends_long_prompt_to_direct_api(self):
        direct_calls = []

        def fake_direct(*args, **kwargs):
            direct_calls.append((args, kwargs))
            return True, '{"content":"ok"}', ""

        long_prompt = "hello " * 2000
        def run():
            return self.service.anthropic_message(
                {
                    "model": "claude-opus-4.8",
                    "messages": [{"role": "user", "content": long_prompt}],
                },
            )

        resp = self._with_fake_direct(fake_direct, run)

        self.assertEqual(resp["content"][0]["text"], "ok")
        self.assertEqual(len(direct_calls), 1)
        self.assertIn("Conversation context follows", direct_calls[0][0][2])
        self.assertIn("user: " + long_prompt.strip(), direct_calls[0][0][2])

    def test_anthropic_message_sends_workspace_questions_to_duo(self):
        with open(os.path.join(self.tmp, "local-fast.txt"), "w",
                  encoding="utf-8") as fh:
            fh.write("hello")
        direct_calls = []

        def fake_direct(*args, **kwargs):
            direct_calls.append((args, kwargs))
            return True, '{"content":"from duo only"}', ""

        def run():
            return self.service.anthropic_message(
                {
                    "model": "claude-opus-4.8",
                    "messages": [
                        {"role": "user", "content": "что в папке"}
                    ],
                },
            )

        resp = self._with_fake_direct(fake_direct, run)

        self.assertEqual(resp["content"][0]["text"], "from duo only")
        self.assertEqual(len(direct_calls), 1)
        self.assertIn("что в папке", direct_calls[0][0][2])
        self.assertNotIn("local-fast.txt", resp["content"][0]["text"])

    def test_anthropic_message_ignores_claude_code_system_prompt(self):
        direct_calls = []

        def fake_direct(*args, **kwargs):
            direct_calls.append((args, kwargs))
            return True, '{"content":"ok"}', ""

        def run():
            return self.service.anthropic_message(
                {
                    "model": "claude-opus-4.8",
                    "system": "You are Claude Code, Anthropic's official CLI.",
                    "messages": [
                        {"role": "user", "content": "write a short poem"},
                        {"role": "assistant", "content": "last line is here"},
                        {"role": "user", "content": "actual task"},
                    ],
                },
            )

        self._with_fake_direct(fake_direct, run)

        sent_goal = direct_calls[-1][0][2]
        self.assertIn("user: write a short poem", sent_goal)
        self.assertIn("assistant: last line is here", sent_goal)
        self.assertIn("user: actual task", sent_goal)
        self.assertNotIn("Claude Code", sent_goal)

    def test_anthropic_message_reuses_duo_session_for_next_turn(self):
        direct_calls = []

        def fake_direct(*args, **kwargs):
            direct_calls.append((args, kwargs))
            if len(direct_calls) == 1:
                return True, '{"content":"first","workflowId":"424242"}', ""
            return True, '{"content":"second"}', ""

        headers = {"X-Claude-Code-Session-Id": "claude-session-1"}
        def run():
            self.service.anthropic_message(
                {
                    "model": "claude-opus-4.8",
                    "messages": [{"role": "user", "content": "write poem"}],
                },
                headers=headers,
            )
            return self.service.anthropic_message(
                {
                    "model": "claude-opus-4.8",
                    "messages": [
                        {"role": "user", "content": "write poem"},
                        {"role": "assistant", "content": "poem text"},
                        {"role": "user", "content": "what is the last line"},
                    ],
                },
                headers=headers,
            )

        resp = self._with_fake_direct(fake_direct, run)

        self.assertEqual(resp["content"][0]["text"], "second")
        self.assertEqual(direct_calls[1][1]["existing_session_id"], "424242")
        second_goal = direct_calls[1][0][2]
        self.assertIn("what is the last line", second_goal)
        self.assertNotIn("poem text", second_goal)

    def test_anthropic_message_without_session_header_is_stateless(self):
        direct_calls = []

        def fake_direct(*args, **kwargs):
            direct_calls.append((args, kwargs))
            return True, '{"content":"ok","workflowId":"424242"}', ""

        body = {
            "model": "claude-opus-4.8",
            "messages": [{"role": "user", "content": "same prompt"}],
        }
        def run():
            self.service.anthropic_message(body)
            self.service.anthropic_message(body)

        self._with_fake_direct(fake_direct, run)

        self.assertEqual(len(direct_calls), 2)
        self.assertIsNone(direct_calls[0][1]["existing_session_id"])
        self.assertIsNone(direct_calls[1][1]["existing_session_id"])

    def test_credit_failure_detector_matches_gitlab_wording(self):
        text = (
            "403 Forbidden - session failed to start due to insufficient "
            "GitLab credits. Purchase more credits to continue."
        )
        self.assertTrue(self.service._looks_like_credit_failure(text))

    def test_context_selection_refreshes_discovery_before_failing(self):
        empty_storage = Storage(
            os.path.join(self.tmp, "empty-contexts.sqlite3"),
            vault=TokenVault(allow_dev_fallback=True),
        )
        try:
            svc = Service(empty_storage, base_url="https://gitlab.example")
            account_id = empty_storage.add_account(
                "gemitrial", "glpat-GOODTOKEN", gitlab_user_id=5)

            def fake_discovery():
                empty_storage.add_context(
                    account_id, "sukablya598-group", "sukablya598-project")
                return [{"account_id": account_id, "contexts": 1, "errors": []}]

            svc.discover_all_account_groups = fake_discovery

            ctx = svc._ensure_active_context()

            self.assertEqual(ctx["username"], "gemitrial")
            self.assertEqual(ctx["group_path"], "sukablya598-group")
            self.assertEqual(ctx["project_slug"], "sukablya598-project")
        finally:
            empty_storage.close()

    def test_direct_transport_failure_does_not_launch_external_program(self):
        original_backend = config.DEFAULT_DUO_BACKEND
        original_direct = service_module.run_duo_direct
        calls = []

        def fake_direct(*args, **kwargs):
            calls.append("direct")
            return (
                False,
                "",
                "Duo WebSocket reconnect failed after 5 attempt(s): "
                "Connection to remote host was lost.",
            )

        try:
            config.DEFAULT_DUO_BACKEND = "direct"
            service_module.run_duo_direct = fake_direct
            ctx = self.storage.list_contexts()[0]
            spec = ContextSpec(
                token="glpat-VERYSECRETTOKEN",
                group_path=ctx["group_path"],
                project_slug=ctx["project_slug"],
            )

            ok, out, err, backend = self.service._run_duo_backend(
                ctx,
                spec,
                "claude_opus_4_8",
                "hello",
            )
        finally:
            config.DEFAULT_DUO_BACKEND = original_backend
            service_module.run_duo_direct = original_direct

        self.assertFalse(ok)
        self.assertEqual(out, "")
        self.assertIn("Duo WebSocket reconnect failed", err)
        self.assertEqual(backend, "direct")
        self.assertEqual(calls, ["direct"])

    def test_auto_backend_is_direct_api_only(self):
        original_backend = config.DEFAULT_DUO_BACKEND
        original_direct = service_module.run_duo_direct
        calls = []

        def fake_direct(*args, **kwargs):
            calls.append("direct")
            return False, "", "api transport failed"

        try:
            config.DEFAULT_DUO_BACKEND = "auto"
            service_module.run_duo_direct = fake_direct
            ctx = self.storage.list_contexts()[0]
            spec = ContextSpec(
                token="glpat-VERYSECRETTOKEN",
                group_path=ctx["group_path"],
                project_slug=ctx["project_slug"],
            )

            ok, out, err, backend = self.service._run_duo_backend(
                ctx,
                spec,
                "claude_opus_4_8",
                "hello",
            )
        finally:
            config.DEFAULT_DUO_BACKEND = original_backend
            service_module.run_duo_direct = original_direct

        self.assertFalse(ok)
        self.assertEqual(out, "")
        self.assertEqual(err, "api transport failed")
        self.assertEqual(backend, "direct")
        self.assertEqual(calls, ["direct"])


if __name__ == "__main__":
    unittest.main()
