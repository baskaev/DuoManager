"""Minimal GitLab REST client using only the standard library.

Handles token validation, group/subgroup creation, project creation and
member addition. Designed to be idempotent at the caller level.

GitLab.com may reject top-level group creation with a user token. The
provisioner therefore supports a configurable parent group path under
which subgroups are created as a fallback.
"""

from __future__ import annotations

import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Optional


class GitLabError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(f"GitLab API error {status}: {message}")
        self.status = status
        self.message = message


class GitLabClient:
    def __init__(self, token: str, base_url: str = "https://gitlab.com",
                 timeout: int = 20, auth_type: str = "pat"):
        self.token = token
        self.base_url = base_url.rstrip("/")
        self.api = f"{self.base_url}/api/v4"
        self.timeout = timeout
        auth_type = (auth_type or "pat").lower()
        if auth_type not in ("pat", "oauth"):
            raise ValueError(f"Unsupported auth_type: {auth_type}")
        self.auth_type = auth_type

    # -- auth ---------------------------------------------------------------
    def _auth_headers(self) -> dict:
        """Return auth headers for the configured token type.

        - PAT / personal access tokens use the ``PRIVATE-TOKEN`` header.
        - OAuth access tokens use ``Authorization: Bearer <token>`` (preferred
          over the access_token query parameter).
        """
        if self.auth_type == "oauth":
            return {"Authorization": f"Bearer {self.token}"}
        return {"PRIVATE-TOKEN": self.token}

    # -- HTTP ---------------------------------------------------------------
    def _request(self, method: str, path: str,
                 data: Optional[dict] = None) -> Any:
        url = f"{self.api}{path}"
        body = None
        headers = {"Accept": "application/json"}
        headers.update(self._auth_headers())
        if data is not None:
            body = json.dumps(data).encode("utf-8")
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                raw = resp.read().decode("utf-8")
                return json.loads(raw) if raw else None
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = e.read().decode("utf-8")
            except Exception:
                pass
            raise GitLabError(e.code, detail or e.reason)
        except urllib.error.URLError as e:
            raise GitLabError(0, str(e.reason))

    # -- API methods --------------------------------------------------------
    def get_current_user(self) -> dict:
        """Validate token via GET /user. Raises on invalid token."""
        return self._request("GET", "/user")

    def list_groups(self, owned: bool | None = None,
                    min_access_level: int | None = None,
                    all_available: bool | None = None,
                    per_page: int = 100) -> list[dict]:
        params = {"per_page": per_page}
        if owned is not None:
            params["owned"] = "true" if owned else "false"
        if all_available is not None:
            params["all_available"] = "true" if all_available else "false"
        if min_access_level is not None:
            params["min_access_level"] = min_access_level

        groups: list[dict] = []
        page = 1
        while True:
            params["page"] = page
            query = urllib.parse.urlencode(params)
            batch = self._request("GET", f"/groups?{query}")
            if not batch:
                break
            groups.extend(batch)
            if len(batch) < per_page:
                break
            page += 1
        return groups

    def find_group(self, full_path: str) -> Optional[dict]:
        encoded = urllib.parse.quote(full_path, safe="")
        try:
            return self._request("GET", f"/groups/{encoded}")
        except GitLabError as e:
            if e.status == 404:
                return None
            raise

    def list_group_members(self, group_id_or_path: int | str,
                           per_page: int = 100) -> list[dict]:
        encoded = urllib.parse.quote(str(group_id_or_path), safe="")
        members: list[dict] = []
        page = 1
        while True:
            batch = self._request(
                "GET",
                f"/groups/{encoded}/members/all?per_page={per_page}&page={page}",
            )
            if not batch:
                break
            members.extend(batch)
            if len(batch) < per_page:
                break
            page += 1
        return members

    def list_group_projects(self, group_id_or_path: int | str,
                            per_page: int = 100) -> list[dict]:
        encoded = urllib.parse.quote(str(group_id_or_path), safe="")
        projects: list[dict] = []
        page = 1
        while True:
            batch = self._request(
                "GET",
                f"/groups/{encoded}/projects?per_page={per_page}&page={page}",
            )
            if not batch:
                break
            projects.extend(batch)
            if len(batch) < per_page:
                break
            page += 1
        return projects

    def create_group(self, name: str, path: str,
                     parent_id: Optional[int] = None) -> dict:
        data = {"name": name, "path": path, "visibility": "private"}
        if parent_id is not None:
            data["parent_id"] = parent_id
        return self._request("POST", "/groups", data)

    def find_project(self, full_path: str) -> Optional[dict]:
        encoded = urllib.parse.quote(full_path, safe="")
        try:
            return self._request("GET", f"/projects/{encoded}")
        except GitLabError as e:
            if e.status == 404:
                return None
            raise

    def create_project(self, name: str, namespace_id: int,
                       path: Optional[str] = None) -> dict:
        data = {"name": name, "namespace_id": namespace_id, "visibility": "private"}
        if path:
            data["path"] = path
        return self._request("POST", "/projects", data)

    def add_group_member(self, group_id: int, user_id: int,
                         access_level: int = 30) -> dict:
        data = {"user_id": user_id, "access_level": access_level}
        try:
            return self._request("POST", f"/groups/{group_id}/members", data)
        except GitLabError as e:
            if e.status == 409:  # already a member -> idempotent success
                return {"already_member": True, "user_id": user_id}
            raise
