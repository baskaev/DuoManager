import os
import sqlite3
import tempfile
import unittest

from duomanager.security import TokenVault
from duomanager.storage import Storage


class TestStorage(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.db = os.path.join(self.tmp, "t.sqlite3")
        self.storage = Storage(self.db, vault=TokenVault(allow_dev_fallback=True))

    def tearDown(self):
        self.storage.close()

    def test_account_token_never_public(self):
        aid = self.storage.add_account("alice", "glpat-SECRETTOKEN123", 11)
        accounts = self.storage.list_accounts()
        self.assertEqual(len(accounts), 1)
        pub = accounts[0]
        self.assertNotIn("token", pub)             # only token_masked exposed
        self.assertIn("token_masked", pub)
        self.assertNotIn("SECRETTOKEN123", pub["token_masked"])
        # internal decrypt still works
        self.assertEqual(self.storage.get_account_token(aid),
                         "glpat-SECRETTOKEN123")

    def test_account_idempotent_upsert(self):
        self.storage.add_account("bob", "token-1", 1)
        self.storage.add_account("bob", "token-2", 1)
        self.assertEqual(len(self.storage.list_accounts()), 1)

    def test_groups_projects_members_persist(self):
        aid = self.storage.add_account("carol", "tok", 5)
        gid = self.storage.add_group(aid, "carol-duo-1", "Carol Duo 1", 100)
        gid2 = self.storage.add_group(aid, "carol-duo-1", "Carol Duo 1", 100)
        self.assertEqual(gid, gid2)  # idempotent
        pid = self.storage.add_project(gid, "carol-duo-1-project", 200)
        self.storage.add_project(gid, "carol-duo-1-project", 200)
        self.storage.add_member(gid, aid)
        self.storage.add_member(gid, aid)  # idempotent
        self.assertEqual(len(self.storage.list_groups()), 1)
        self.assertEqual(len(self.storage.list_projects()), 1)
        self.assertEqual(len(self.storage.list_members(gid)), 1)

    def test_context_persistence_and_availability(self):
        aid = self.storage.add_account("dan", "tok", 7)
        cid = self.storage.add_context(aid, "dan-duo-1", "dan-duo-1-project")
        self.storage.add_context(aid, "dan-duo-1", "dan-duo-1-project")  # idempotent
        contexts = self.storage.list_contexts()
        self.assertEqual(len(contexts), 1)
        self.assertEqual(contexts[0]["username"], "dan")
        self.storage.set_context_available(cid, False)
        self.assertEqual(self.storage.get_context(cid)["available"], 0)

    def test_duo_session_roundtrip(self):
        aid = self.storage.add_account("dan", "tok", 7)
        cid = self.storage.add_context(aid, "dan-duo-1", "dan-duo-1-project")
        self.assertIsNone(self.storage.get_duo_session("session-a", cid))
        self.storage.set_duo_session("session-a", cid, "12345")
        self.assertEqual(self.storage.get_duo_session("session-a", cid), "12345")
        self.storage.set_duo_session("session-a", cid, "67890")
        self.assertEqual(self.storage.get_duo_session("session-a", cid), "67890")

    def test_settings_roundtrip(self):
        self.storage.set_setting("workspace", "C:/x")
        self.assertEqual(self.storage.get_setting("workspace"), "C:/x")
        self.assertIsNone(self.storage.get_setting("missing"))

    def test_oauth_token_metadata_roundtrip(self):
        aid = self.storage.add_account(
            "olive", "access-tok", gitlab_user_id=3, source="oauth",
            auth_type="oauth", refresh_token="refresh-tok",
            expires_at=12345.0)
        row = self.storage.get_account(aid)
        self.assertEqual(row["auth_type"], "oauth")
        self.assertEqual(row["expires_at"], 12345.0)
        # refresh token stored encrypted, decrypts back
        self.assertNotIn("refresh-tok", row["refresh_token_enc"])
        self.assertEqual(self.storage.get_account_refresh_token(aid),
                         "refresh-tok")
        # public dict never leaks refresh token
        pub = self.storage.list_accounts()[0]
        self.assertEqual(pub["auth_type"], "oauth")
        self.assertNotIn("refresh_token", pub)
        self.assertNotIn("refresh_token_enc", pub)

    def test_update_account_tokens_preserves_refresh_when_omitted(self):
        aid = self.storage.add_account(
            "pam", "a1", gitlab_user_id=1, source="oauth", auth_type="oauth",
            refresh_token="r1", expires_at=1.0)
        self.storage.update_account_tokens(aid, "a2", refresh_token=None,
                                           expires_at=2.0)
        self.assertEqual(self.storage.get_account_token(aid), "a2")
        # refresh token untouched
        self.assertEqual(self.storage.get_account_refresh_token(aid), "r1")

    def test_legacy_db_migration_adds_columns(self):
        legacy = os.path.join(self.tmp, "legacy.sqlite3")
        conn = sqlite3.connect(legacy)
        # Old schema: accounts without auth_type/refresh_token_enc/expires_at.
        conn.executescript(
            "CREATE TABLE accounts ("
            " id INTEGER PRIMARY KEY AUTOINCREMENT,"
            " username TEXT UNIQUE NOT NULL,"
            " gitlab_user_id INTEGER,"
            " token_enc TEXT NOT NULL,"
            " token_status TEXT DEFAULT 'unknown',"
            " available INTEGER DEFAULT 1,"
            " source TEXT DEFAULT 'manual',"
            " error_history TEXT DEFAULT '[]',"
            " created_at REAL);")
        conn.execute(
            "INSERT INTO accounts(username, token_enc) VALUES('old', 'x')")
        conn.commit()
        conn.close()

        # Opening with Storage must migrate without losing the existing row.
        store = Storage(legacy, vault=TokenVault(allow_dev_fallback=True))
        try:
            cols = {r["name"] for r in
                    store._conn.execute("PRAGMA table_info(accounts)").fetchall()}
            self.assertIn("auth_type", cols)
            self.assertIn("refresh_token_enc", cols)
            self.assertIn("expires_at", cols)
            accs = store.list_accounts()
            self.assertEqual(len(accs), 1)
            self.assertEqual(accs[0]["username"], "old")
            self.assertEqual(accs[0]["auth_type"], "pat")  # default
        finally:
            store.close()

    def test_persistence_across_reopen(self):
        self.storage.add_account("eve", "tok", 9)
        self.storage.close()
        reopened = Storage(self.db, vault=TokenVault(allow_dev_fallback=True))
        try:
            self.assertEqual(len(reopened.list_accounts()), 1)
        finally:
            reopened.close()


if __name__ == "__main__":
    unittest.main()
