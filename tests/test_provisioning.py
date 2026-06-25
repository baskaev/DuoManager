import os
import tempfile
import unittest

from duomanager.provisioning import provision_all, slugify
from duomanager.security import TokenVault
from duomanager.storage import Storage


class FakeGitLab:
    """In-memory fake of the bits of GitLabClient used by provisioning."""
    _groups = {}    # full_path -> id
    _projects = {}  # full_path -> id
    _members = set()
    _gid = 1000
    _pid = 2000

    def __init__(self, token, base_url="https://gitlab.com", auth_type="pat"):
        self.token = token
        self.auth_type = auth_type

    def find_group(self, full_path):
        gid = FakeGitLab._groups.get(full_path)
        return {"id": gid, "full_path": full_path} if gid else None

    def create_group(self, name, path, parent_id=None):
        FakeGitLab._gid += 1
        full = path if parent_id is None else f"parent/{path}"
        FakeGitLab._groups[full] = FakeGitLab._gid
        return {"id": FakeGitLab._gid, "full_path": full}

    def find_project(self, full_path):
        pid = FakeGitLab._projects.get(full_path)
        return {"id": pid} if pid else None

    def create_project(self, name, namespace_id, path=None):
        FakeGitLab._pid += 1
        return {"id": FakeGitLab._pid}

    def add_group_member(self, group_id, user_id, access_level=30):
        FakeGitLab._members.add((group_id, user_id))
        return {"id": 1}


class TestProvisioning(unittest.TestCase):
    def setUp(self):
        FakeGitLab._groups = {}
        FakeGitLab._projects = {}
        FakeGitLab._members = set()
        self.tmp = tempfile.mkdtemp()
        self.storage = Storage(os.path.join(self.tmp, "p.sqlite3"),
                               vault=TokenVault(allow_dev_fallback=True))
        self.storage.add_account("alice", "tok-a", 1)
        self.storage.add_account("bob", "tok-b", 2)

    def tearDown(self):
        self.storage.close()

    def test_slugify(self):
        self.assertEqual(slugify("Alice Smith!"), "alice-smith")

    def test_provision_creates_groups_projects_contexts(self):
        results = provision_all(self.storage, "https://gitlab.com",
                                client_factory=FakeGitLab)
        self.assertEqual(len(results), 2)
        # 2 accounts * 5 groups
        self.assertEqual(len(self.storage.list_groups()), 10)
        self.assertEqual(len(self.storage.list_projects()), 10)
        self.assertEqual(len(self.storage.list_contexts()), 10)

    def test_provision_is_idempotent(self):
        provision_all(self.storage, "https://gitlab.com", client_factory=FakeGitLab)
        provision_all(self.storage, "https://gitlab.com", client_factory=FakeGitLab)
        self.assertEqual(len(self.storage.list_groups()), 10)
        self.assertEqual(len(self.storage.list_projects()), 10)
        self.assertEqual(len(self.storage.list_contexts()), 10)

    def test_members_added_for_all_accounts(self):
        provision_all(self.storage, "https://gitlab.com", client_factory=FakeGitLab)
        groups = self.storage.list_groups()
        for g in groups:
            members = self.storage.list_members(g["id"])
            self.assertEqual(len(members), 2)  # both accounts in each group


if __name__ == "__main__":
    unittest.main()
