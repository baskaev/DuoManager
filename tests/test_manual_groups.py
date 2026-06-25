import os
import tempfile
import unittest
from unittest import mock

from duomanager.security import TokenVault
from duomanager.service import Service
from duomanager.storage import Storage


class FakeGitLabClient:
    def __init__(self, token, base_url="https://gitlab.example", auth_type="pat"):
        self.token = token
        self.base_url = base_url
        self.auth_type = auth_type

    def find_group(self, full_path):
        return {"id": 101, "full_path": full_path, "name": "Demo Group"}

    def list_groups(self, owned=True):
        return [{"id": 101, "full_path": "team/demo", "name": "Demo Group"}]

    def list_group_projects(self, group_id_or_path):
        return [{"id": 202, "path": "demo-project", "name": "Demo Project"}]

    def find_project(self, full_path):
        return {"id": 202, "path_with_namespace": full_path}

    def list_group_members(self, group_id_or_path):
        return [
            {"id": 11, "username": "alice", "name": "Alice",
             "state": "active", "access_level": 30},
            {"id": 12, "username": "bob", "name": "Bob",
             "state": "active", "access_level": 30},
        ]


class BlockedGitLabClient(FakeGitLabClient):
    def list_groups(self, owned=True):
        raise RuntimeError(
            'GitLab API error 403: {"message":"403 Forbidden - '
            'Your account has been blocked."}')


class TestManualGroups(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.storage = Storage(
            os.path.join(self.tmp, "manual.sqlite3"),
            vault=TokenVault(allow_dev_fallback=True),
        )
        self.service = Service(self.storage, base_url="https://gitlab.example")
        self.owner_id = self.storage.add_account(
            "owner", "owner-token", gitlab_user_id=11)

    def tearDown(self):
        self.storage.close()

    def test_add_manual_group_creates_group_context_and_members(self):
        with mock.patch("duomanager.service.GitLabClient", FakeGitLabClient):
            result = self.service.add_manual_group(
                self.owner_id, "team/demo", project_slug="")

        self.assertEqual(result["group_path"], "team/demo")
        self.assertEqual(result["project_slug"], "demo-project")
        self.assertEqual(result["members"], 2)

        groups = self.storage.list_groups()
        self.assertEqual(groups[0]["owner_username"], "owner")
        self.assertEqual(groups[0]["member_count"], 2)

        contexts = self.storage.list_contexts()
        self.assertEqual(contexts[0]["group_path"], "team/demo")
        self.assertEqual(contexts[0]["project_slug"], "demo-project")

        members = self.storage.list_group_members()
        self.assertEqual([m["username"] for m in members], ["alice", "bob"])
        self.assertEqual(members[0]["linked_username"], "owner")

    def test_credit_status_is_visible_on_public_account(self):
        self.service.set_account_credit_status(
            self.owner_id, "exhausted", credits_remaining=0, error="402")
        public = self.storage.list_accounts()[0]
        self.assertEqual(public["credit_status"], "exhausted")
        self.assertEqual(public["credits_remaining"], 0)
        self.assertEqual(public["last_credit_error"], "402")

    def test_discover_account_groups_imports_projects_members_and_contexts(self):
        self.storage.add_account("bob", "bob-token", gitlab_user_id=12)

        with mock.patch("duomanager.service.GitLabClient", FakeGitLabClient):
            result = self.service.discover_account_groups(self.owner_id)

        self.assertEqual(result["groups"], 1)
        self.assertEqual(result["projects"], 1)
        self.assertEqual(result["members"], 2)
        self.assertEqual(result["errors"], [])

        groups = self.storage.list_groups()
        self.assertEqual(groups[0]["group_path"], "team/demo")
        self.assertEqual(groups[0]["owner_username"], "owner")
        self.assertEqual(groups[0]["member_count"], 2)

        projects = self.storage.list_projects_for_group(groups[0]["id"])
        self.assertEqual(projects[0]["project_slug"], "demo-project")

        members = self.storage.list_group_members(groups[0]["id"])
        self.assertEqual([m["linked_username"] for m in members], ["owner", "bob"])

        contexts = self.storage.list_contexts()
        self.assertEqual(
            sorted((c["username"], c["group_path"], c["project_slug"])
                   for c in contexts),
            [
                ("bob", "team/demo", "demo-project"),
                ("owner", "team/demo", "demo-project"),
            ],
        )

    def test_discovery_report_marks_blocked_account_unavailable(self):
        with mock.patch("duomanager.service.GitLabClient", BlockedGitLabClient):
            result = self.service.discover_account_groups_report(self.owner_id)

        self.assertEqual(result["groups"], 0)
        self.assertTrue(result["errors"])
        public = self.storage.list_accounts()[0]
        self.assertEqual(public["token_status"], "blocked")
        self.assertFalse(public["available"])


if __name__ == "__main__":
    unittest.main()
