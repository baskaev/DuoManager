import unittest
from unittest import mock
import json
import urllib.parse

from duomanager import gitlab_client
from duomanager.gitlab_client import GitLabClient


class _FakeResp:
    def __init__(self, payload):
        self._payload = payload

    def read(self):
        return self._payload.encode("utf-8")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class TestGitLabClientAuth(unittest.TestCase):
    def _capture_request(self, client):
        captured = {}

        def fake_urlopen(req, timeout=None):
            captured["headers"] = dict(req.headers)
            captured["url"] = req.full_url
            return _FakeResp('{"id": 1, "username": "x"}')

        with mock.patch.object(gitlab_client.urllib.request, "urlopen",
                               side_effect=fake_urlopen):
            client.get_current_user()
        return captured

    def test_pat_uses_private_token_header(self):
        client = GitLabClient("glpat-abc", auth_type="pat")
        captured = self._capture_request(client)
        # urllib normalizes header names to capitalized form.
        self.assertEqual(captured["headers"].get("Private-token"), "glpat-abc")
        self.assertNotIn("Authorization", captured["headers"])

    def test_oauth_uses_bearer_authorization_header(self):
        client = GitLabClient("oauth-xyz", auth_type="oauth")
        captured = self._capture_request(client)
        self.assertEqual(captured["headers"].get("Authorization"),
                         "Bearer oauth-xyz")
        self.assertNotIn("Private-token", captured["headers"])

    def test_invalid_auth_type_rejected(self):
        with self.assertRaises(ValueError):
            GitLabClient("t", auth_type="bogus")

    def test_list_groups_uses_owned_filter_and_paginates(self):
        client = GitLabClient("glpat-abc", auth_type="pat")
        urls = []

        def fake_urlopen(req, timeout=None):
            urls.append(req.full_url)
            parsed = urllib.parse.urlparse(req.full_url)
            query = urllib.parse.parse_qs(parsed.query)
            page = int(query["page"][0])
            payload = (
                [{"id": 1, "full_path": "team/a"},
                 {"id": 2, "full_path": "team/b"}]
                if page == 1
                else [{"id": 3, "full_path": "team/c"}]
            )
            return _FakeResp(json.dumps(payload))

        with mock.patch.object(gitlab_client.urllib.request, "urlopen",
                               side_effect=fake_urlopen):
            groups = client.list_groups(owned=True, per_page=2)

        self.assertEqual([g["id"] for g in groups], [1, 2, 3])
        first = urllib.parse.parse_qs(urllib.parse.urlparse(urls[0]).query)
        self.assertEqual(first["owned"], ["true"])
        self.assertEqual(first["per_page"], ["2"])
        self.assertEqual(first["page"], ["1"])
        second = urllib.parse.parse_qs(urllib.parse.urlparse(urls[1]).query)
        self.assertEqual(second["page"], ["2"])


if __name__ == "__main__":
    unittest.main()
