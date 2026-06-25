import os
import tempfile
import time
import unittest
from unittest import mock

from duomanager import oauth
from duomanager import config
from duomanager import service as service_module
from duomanager.security import TokenVault
from duomanager.service import Service
from duomanager.storage import Storage


class TestServiceOAuth(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.storage = Storage(os.path.join(self.tmp, "svc.sqlite3"),
                               vault=TokenVault(allow_dev_fallback=True))
        self.service = Service(self.storage, base_url="https://gitlab.example")
        self.storage.set_setting("oauth_client_id", "cid")
        self.storage.set_setting("oauth_client_secret", "csecret")

    def tearDown(self):
        self.storage.close()

    def test_callback_stores_oauth_auth_type_and_refresh_metadata(self):
        token_resp = {
            "access_token": "access-1",
            "refresh_token": "refresh-1",
            "expires_in": 7200,
            "created_at": 1000.0,
        }
        with mock.patch.object(oauth, "exchange_code", return_value=token_resp), \
                mock.patch.object(self.service, "add_account_with_token",
                                  wraps=self.service.add_account_with_token):
            with mock.patch("duomanager.service.GitLabClient") as Client:
                Client.return_value.get_current_user.return_value = {
                    "id": 42, "username": "oauthuser"}
                self.storage.set_setting("oauth_state", "st")
                pub = self.service.oauth_handle_callback("code", "st")

        self.assertEqual(pub["username"], "oauthuser")
        self.assertEqual(pub["auth_type"], "oauth")
        # No plaintext/refresh token leaks in the public dict.
        self.assertNotIn("token", pub)
        self.assertNotIn("refresh_token", pub)
        self.assertNotIn("refresh_token_enc", pub)

        row = self.storage.get_account(pub["id"])
        self.assertEqual(row["auth_type"], "oauth")
        self.assertEqual(row["expires_at"], 1000.0 + 7200)
        # Refresh token stored only encrypted.
        self.assertIsNotNone(row["refresh_token_enc"])
        self.assertNotIn("refresh-1", row["refresh_token_enc"])
        self.assertEqual(
            self.storage.get_account_refresh_token(pub["id"]), "refresh-1")

    def test_pat_account_not_refreshed(self):
        with mock.patch("duomanager.service.GitLabClient") as Client:
            Client.return_value.get_current_user.return_value = {
                "id": 1, "username": "pat"}
            pub = self.service.add_account_with_token("glpat-x", auth_type="pat")
        with mock.patch.object(oauth, "refresh_token") as rt:
            token = self.service.ensure_fresh_token(pub["id"])
        rt.assert_not_called()
        self.assertEqual(token, "glpat-x")

    def test_refresh_before_use_when_expired(self):
        aid = self.storage.add_account(
            "oauthuser", "old-access", gitlab_user_id=7, source="oauth",
            auth_type="oauth", refresh_token="old-refresh",
            expires_at=time.time() - 10)  # already expired

        new_resp = {
            "access_token": "new-access",
            "refresh_token": "new-refresh",
            "expires_in": 7200,
        }
        with mock.patch.object(oauth, "refresh_token",
                               return_value=new_resp) as rt:
            token = self.service.ensure_fresh_token(aid)

        rt.assert_called_once()
        # Called with saved client credentials + refresh token.
        args = rt.call_args.args
        self.assertIn("cid", args)
        self.assertIn("csecret", args)
        self.assertIn("old-refresh", args)

        self.assertEqual(token, "new-access")
        # Persisted rotated tokens.
        self.assertEqual(self.storage.get_account_token(aid), "new-access")
        self.assertEqual(
            self.storage.get_account_refresh_token(aid), "new-refresh")
        row = self.storage.get_account(aid)
        self.assertGreater(row["expires_at"], time.time())

    def test_not_refreshed_when_still_valid(self):
        aid = self.storage.add_account(
            "oauthuser", "valid-access", gitlab_user_id=7, source="oauth",
            auth_type="oauth", refresh_token="r",
            expires_at=time.time() + 3600)  # plenty of time left
        with mock.patch.object(oauth, "refresh_token") as rt:
            token = self.service.ensure_fresh_token(aid)
        rt.assert_not_called()
        self.assertEqual(token, "valid-access")

    def test_direct_api_refreshes_oauth_first(self):
        # workspace
        ws = os.path.join(self.tmp, "ws")
        os.makedirs(ws, exist_ok=True)
        self.service.set_workspace(ws)

        aid = self.storage.add_account(
            "oauthuser", "old-access", gitlab_user_id=7, source="oauth",
            auth_type="oauth", refresh_token="old-refresh",
            expires_at=time.time() - 10)
        cid = self.storage.add_context(aid, "grp", "proj")

        captured = {}

        def fake_direct(context, model, goal, workspace, timeout,
                        existing_session_id=None, filesystem_scope="workspace"):
            captured["token"] = context.token
            return True, '{"content":"ok","workflowId":"wf-1"}', ""

        new_resp = {"access_token": "new-access", "refresh_token": "new-refresh",
                    "expires_in": 7200}
        original_backend = config.DEFAULT_DUO_BACKEND
        original_direct = service_module.run_duo_direct
        try:
            config.DEFAULT_DUO_BACKEND = "direct"
            service_module.run_duo_direct = fake_direct
            with mock.patch.object(oauth, "refresh_token", return_value=new_resp):
                self.service.active_context_id = cid
                self.service.anthropic_message({
                    "model": "claude-opus-4.8",
                    "messages": [{"role": "user", "content": "hi"}],
                })
        finally:
            config.DEFAULT_DUO_BACKEND = original_backend
            service_module.run_duo_direct = original_direct

        self.assertEqual(captured["token"], "new-access")


if __name__ == "__main__":
    unittest.main()
