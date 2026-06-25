"""Application service layer.

Coordinates storage, GitLab, provisioning, context selection and the
runtime state shown in the UI: workspace, active context and status.

This layer never exposes plaintext GitLab tokens to callers.
"""

from __future__ import annotations

import os
import threading
import time
import uuid
from typing import Optional

from . import config, oauth
from .context_manager import NoAvailableContext, select_first, select_next
from .direct_duo import DirectDuoContext, run_duo_direct
from .gitlab_client import GitLabClient, GitLabError
from .provisioning import provision_all
from .runner import (
    ContextSpec,
    extract_duo_answer,
    extract_duo_session_id,
)
from .storage import Storage

STATUS_IDLE = "idle"
STATUS_ACTIVE = "active"
STATUS_SWITCHING = "switching"
STATUS_ERROR = "error"

# Refresh OAuth tokens this many seconds before their actual expiry to avoid
# racing the deadline mid-request.
OAUTH_REFRESH_LEEWAY = 60
DUO_SESSION_KEY_VERSION = "duomanager-direct-v5"


class Service:
    def __init__(self, storage: Storage, base_url: str | None = None):
        self.storage = storage
        self.base_url = base_url or config.DEFAULT_GITLAB_URL
        self.status = STATUS_IDLE
        self.active_context_id: Optional[int] = None
        self._lock = threading.RLock()
        self._discovery_lock = threading.RLock()
        self._discovery_running = False

    # -- workspace ----------------------------------------------------------
    @property
    def workspace(self) -> Optional[str]:
        return self.storage.get_setting("workspace")

    def set_workspace(self, path: str) -> dict:
        if not path or not os.path.isdir(path):
            raise ValueError(f"Workspace directory does not exist: {path}")
        path = os.path.abspath(path)
        self.storage.set_setting("workspace", path)
        self.storage.log(f"Workspace set to: {path}", category="workspace")
        return {"workspace": path}

    def workspace_ready(self) -> bool:
        ws = self.workspace
        return bool(ws and os.path.isdir(ws))

    # -- filesystem scope ---------------------------------------------------
    @property
    def filesystem_scope(self) -> str:
        scope = self.storage.get_setting(
            "filesystem_scope", config.DEFAULT_FILESYSTEM_SCOPE)
        scope = str(scope or "workspace").lower()
        return scope if scope in {"workspace", "desktop", "all"} else "workspace"

    def filesystem_snapshot(self) -> dict:
        roots = []
        if self.workspace:
            roots.append(os.path.abspath(self.workspace))
        if self.filesystem_scope == "desktop":
            desktop = os.path.abspath(
                os.path.join(os.path.expanduser("~"), "Desktop"))
            if os.path.isdir(desktop):
                roots.append(desktop)
        elif self.filesystem_scope == "all":
            roots = ["ALL FILESYSTEM"]
        unique_roots = []
        for root in roots:
            if root not in unique_roots:
                unique_roots.append(root)
        return {
            "scope": self.filesystem_scope,
            "read_roots": unique_roots,
            "write_root": (
                "ALL FILESYSTEM"
                if self.filesystem_scope == "all"
                else os.path.abspath(self.workspace) if self.workspace else None
            ),
        }

    def set_filesystem_scope(self, scope: str) -> dict:
        scope = str(scope or "").lower()
        if scope not in {"workspace", "desktop", "all"}:
            raise ValueError(
                "Invalid filesystem scope. Use 'workspace', 'desktop' or 'all'.")
        self.storage.set_setting("filesystem_scope", scope)
        self.storage.log(
            f"Filesystem scope set to: {scope}", category="filesystem")
        return self.filesystem_snapshot()

    # -- accounts -----------------------------------------------------------
    def add_account_with_token(self, token: str, source: str = "manual",
                               auth_type: str = "pat",
                               refresh_token: str | None = None,
                               expires_at: float | None = None,
                               discover: bool = False) -> dict:
        """Validate token via /user, then persist the account.

        ``auth_type`` selects the header used for GitLab API calls: ``pat``
        uses PRIVATE-TOKEN, ``oauth`` uses Authorization: Bearer.
        """
        client = GitLabClient(token, base_url=self.base_url, auth_type=auth_type)
        try:
            user = client.get_current_user()
        except GitLabError as e:
            self.storage.log(f"Token validation failed: {e.message}",
                             level="error", category="account")
            raise ValueError(f"Invalid GitLab token: {e.message}")
        account_id = self.storage.add_account(
            username=user["username"], token=token,
            gitlab_user_id=user["id"], source=source, token_status="valid",
            auth_type=auth_type, refresh_token=refresh_token,
            expires_at=expires_at)
        self.storage.log(f"Account added: {user['username']}", category="account")
        row = self.storage.get_account(account_id)
        public = self.storage._account_public(row)
        if discover:
            public["discovery"] = self.discover_account_groups_report(account_id)
            if public["discovery"].get("errors"):
                public["discovery_error"] = "; ".join(public["discovery"]["errors"])
        return public

    def _client_for_account(self, account_id: int) -> GitLabClient:
        row = self.storage.get_account(account_id)
        if not row:
            raise ValueError(f"Account {account_id} not found.")
        token = self.ensure_fresh_token(account_id)
        auth_type = (row["auth_type"] if "auth_type" in row.keys() else "pat") or "pat"
        return GitLabClient(token, base_url=self.base_url, auth_type=auth_type)

    # -- OAuth --------------------------------------------------------------
    def oauth_authorize_url(self) -> str:
        client_id = self.storage.get_setting("oauth_client_id")
        if not client_id:
            raise ValueError("OAuth client_id is not configured.")
        redirect = self.storage.get_setting(
            "oauth_redirect", config.DEFAULT_OAUTH_REDIRECT)
        url, state = oauth.build_authorize_url(
            self.base_url, client_id, redirect, scope=config.DEFAULT_OAUTH_SCOPE)
        self.storage.set_setting("oauth_state", state)
        return url

    def oauth_handle_callback(self, code: str, state: str) -> dict:
        expected = self.storage.get_setting("oauth_state")
        if expected and state != expected:
            raise ValueError("OAuth state mismatch.")
        client_id = self.storage.get_setting("oauth_client_id")
        client_secret = self.storage.get_setting("oauth_client_secret")
        redirect = self.storage.get_setting(
            "oauth_redirect", config.DEFAULT_OAUTH_REDIRECT)
        token_resp = oauth.exchange_code(
            self.base_url, client_id, client_secret, code, redirect)
        token = token_resp.get("access_token")
        if not token:
            raise ValueError("OAuth did not return an access_token.")
        refresh_token = token_resp.get("refresh_token")
        expires_at = self._compute_expires_at(token_resp)
        return self.add_account_with_token(
            token, source="oauth", auth_type="oauth",
            refresh_token=refresh_token, expires_at=expires_at)

    @staticmethod
    def _compute_expires_at(token_resp: dict) -> Optional[float]:
        """Derive an absolute expiry timestamp from an OAuth token response.

        Prefers ``expires_in`` relative to ``created_at`` (epoch seconds) when
        present, otherwise relative to now. Returns None when the response does
        not declare an expiry (non-expiring token).
        """
        expires_in = token_resp.get("expires_in")
        if expires_in is None:
            return None
        try:
            expires_in = float(expires_in)
        except (TypeError, ValueError):
            return None
        base = token_resp.get("created_at")
        try:
            base = float(base) if base is not None else time.time()
        except (TypeError, ValueError):
            base = time.time()
        return base + expires_in

    # -- OAuth token refresh ------------------------------------------------
    def _oauth_token_expired(self, row, leeway: int = OAUTH_REFRESH_LEEWAY) -> bool:
        """True if an OAuth account's token is expired or near expiry."""
        if (row["auth_type"] or "pat") != "oauth":
            return False
        expires_at = row["expires_at"]
        if not expires_at:
            return False
        return time.time() >= (float(expires_at) - leeway)

    def ensure_fresh_token(self, account_id: int,
                           leeway: int = OAUTH_REFRESH_LEEWAY) -> str:
        """Return a valid access token for an account, refreshing if needed.

        For PAT accounts the stored token is returned unchanged. For OAuth
        accounts whose token is expired or close to expiring, this exchanges
        the saved refresh token for a new access token, persists the new
        access/refresh tokens and expiry, and returns the new access token.

        Plaintext tokens are never logged.
        """
        row = self.storage.get_account(account_id)
        if not row:
            raise ValueError(f"Account {account_id} not found.")
        if not self._oauth_token_expired(row, leeway=leeway):
            return self.storage.get_account_token(account_id)

        refresh_token = self.storage.get_account_refresh_token(account_id)
        if not refresh_token:
            self.storage.set_account_status(account_id, "expired")
            self.storage.add_account_error(
                account_id, "OAuth token expired and no refresh token stored.")
            raise ValueError(
                "OAuth access token expired and no refresh token is available.")

        client_id = self.storage.get_setting("oauth_client_id")
        client_secret = self.storage.get_setting("oauth_client_secret")
        if not client_id or not client_secret:
            raise ValueError(
                "OAuth client credentials are not configured for refresh.")

        self.storage.log(f"Refreshing OAuth token for {row['username']}.",
                         category="oauth")
        try:
            token_resp = oauth.refresh_token(
                self.base_url, client_id, client_secret, refresh_token)
        except Exception as e:  # network / endpoint errors
            self.storage.set_account_status(account_id, "refresh_failed")
            self.storage.add_account_error(
                account_id, f"OAuth refresh failed: {e}")
            self.storage.log(f"OAuth refresh failed for {row['username']}: {e}",
                             level="error", category="oauth")
            raise

        new_token = token_resp.get("access_token")
        if not new_token:
            raise ValueError("OAuth refresh did not return an access_token.")
        new_refresh = token_resp.get("refresh_token")
        new_expires_at = self._compute_expires_at(token_resp)
        self.storage.update_account_tokens(
            account_id, new_token, refresh_token=new_refresh,
            expires_at=new_expires_at, token_status="valid")
        return new_token

    # -- provisioning -------------------------------------------------------
    def provision(self) -> list[dict]:
        parent = self.storage.get_setting("parent_group_path")
        results = provision_all(self.storage, self.base_url,
                                parent_group_path=parent, service=self)
        return results

    # -- manual groups / monitoring ----------------------------------------
    def add_manual_group(self, owner_account_id: int, group_path: str,
                         project_slug: str | None = None) -> dict:
        if not owner_account_id:
            raise ValueError("owner_account_id is required.")
        group_path = (group_path or "").strip().strip("/")
        if not group_path:
            raise ValueError("group_path is required.")

        client = self._client_for_account(owner_account_id)
        group = client.find_group(group_path)
        if not group:
            raise ValueError(f"GitLab group not found or inaccessible: {group_path}")

        full_path = group.get("full_path") or group_path
        name = group.get("name") or full_path.split("/")[-1]
        group_id = self.storage.add_group(
            owner_account_id,
            full_path,
            name,
            gitlab_group_id=group.get("id"),
            status="ready",
        )

        selected_slug = (project_slug or "").strip()
        if not selected_slug:
            projects = client.list_group_projects(group.get("id") or full_path)
            if projects:
                selected_slug = projects[0].get("path") or projects[0].get("name")

        if selected_slug:
            project_full = f"{full_path}/{selected_slug}"
            project = client.find_project(project_full)
            self.storage.add_project(
                group_id,
                selected_slug,
                gitlab_project_id=(project or {}).get("id"),
                status="ready" if project else "configured",
            )
            self.storage.add_context(owner_account_id, full_path, selected_slug)

        self.storage.log(
            f"Group added: {full_path} (owner account id {owner_account_id})",
            category="group",
        )
        synced = self.sync_group_members(group_id)
        if selected_slug:
            self._ensure_group_contexts_for_members(group_id, full_path, selected_slug)
        return {"group_id": group_id, "group_path": full_path,
                "project_slug": selected_slug or None,
                "members": synced["member_count"]}

    def sync_group_members(self, group_id: int) -> dict:
        group = self.storage.get_group(group_id)
        if not group:
            raise ValueError(f"Group {group_id} not found.")
        try:
            client = self._client_for_account(group["owner_account_id"])
            gid = group["gitlab_group_id"] or group["group_path"]
            members = client.list_group_members(gid)
            self.storage.replace_group_members(group_id, members)
            self.storage.set_group_sync_status(
                group_id, "ready", member_count=len(members), error=None)
            for project in self.storage.list_projects_for_group(group_id):
                self._ensure_group_contexts_for_members(
                    group_id, group["group_path"], project["project_slug"])
            self.storage.log(
                f"Synced {len(members)} member(s) for {group['group_path']}.",
                category="group",
            )
            return {"group_id": group_id, "member_count": len(members)}
        except Exception as e:
            self.storage.set_group_sync_status(
                group_id, "sync_error", member_count=None, error=str(e))
            self.storage.log(
                f"Group sync failed for {group['group_path']}: {e}",
                level="error", category="group",
            )
            raise

    def sync_all_groups(self) -> list[dict]:
        results = []
        for group in self.storage.list_groups():
            results.append(self.sync_group_members(group["id"]))
        return results

    def discover_account_groups(self, account_id: int,
                                owned: bool = True) -> dict:
        """Discover GitLab groups/projects/members visible to one account."""
        row = self.storage.get_account(account_id)
        if not row:
            raise ValueError(f"Account {account_id} not found.")
        client = self._client_for_account(account_id)
        groups = client.list_groups(owned=owned)
        result = {
            "account_id": account_id,
            "username": row["username"],
            "groups": 0,
            "projects": 0,
            "members": 0,
            "contexts": 0,
            "errors": [],
        }

        for group in groups:
            full_path = (group.get("full_path") or group.get("path") or "").strip("/")
            if not full_path:
                continue
            group_id = self.storage.add_group(
                account_id,
                full_path,
                group.get("name") or full_path.split("/")[-1],
                gitlab_group_id=group.get("id"),
                status="ready",
            )
            result["groups"] += 1
            gid = group.get("id") or full_path

            try:
                members = client.list_group_members(gid)
                self.storage.replace_group_members(group_id, members)
                self.storage.set_group_sync_status(
                    group_id, "ready", member_count=len(members), error=None)
                result["members"] += len(members)
            except Exception as e:
                message = f"{full_path}: members sync failed: {e}"
                result["errors"].append(message)
                self.storage.set_group_sync_status(
                    group_id, "sync_error", member_count=None, error=str(e))

            try:
                projects = client.list_group_projects(gid)
            except Exception as e:
                projects = []
                result["errors"].append(f"{full_path}: projects sync failed: {e}")

            for project in projects:
                slug = (project.get("path") or project.get("name") or "").strip()
                if not slug:
                    continue
                self.storage.add_project(
                    group_id,
                    slug,
                    gitlab_project_id=project.get("id"),
                    status="ready",
                )
                self.storage.add_context(account_id, full_path, slug)
                result["projects"] += 1
                result["contexts"] += 1
                result["contexts"] += self._ensure_group_contexts_for_members(
                    group_id, full_path, slug)

        self.storage.log(
            f"Discovered {result['groups']} group(s), "
            f"{result['projects']} project(s), {result['members']} member row(s) "
            f"for {row['username']}.",
            category="discover",
        )
        return result

    def discover_all_account_groups(self, owned: bool = True) -> list[dict]:
        results = []
        for account in self.storage.list_accounts():
            results.append(self.discover_account_groups_report(
                int(account["id"]), owned=owned))
        self._record_discovery_run(results)
        return results

    def discover_all_accounts(self, owned: bool = True) -> list[dict]:
        """Compatibility wrapper for full GitLab discovery across accounts."""
        return self.discover_all_account_groups(owned=owned)

    def _record_discovery_run(self, results: list[dict]) -> None:
        summary = {
            "accounts": len(results),
            "groups": len(self.storage.list_groups()),
            "projects": len(self.storage.list_projects()),
            "members": len(self.storage.list_group_members()),
            "contexts": len(self.storage.list_contexts()),
            "errors": sum(len(r.get("errors") or []) for r in results),
        }
        self.storage.set_setting("last_discovery_at", time.time())
        self.storage.set_setting("last_discovery_summary", summary)

    def discovery_snapshot(self) -> dict:
        with self._discovery_lock:
            running = self._discovery_running
        interval = self.storage.get_setting(
            "auto_discovery_interval_seconds",
            config.DEFAULT_DISCOVERY_INTERVAL_SECONDS)
        try:
            interval = int(interval)
        except (TypeError, ValueError):
            interval = config.DEFAULT_DISCOVERY_INTERVAL_SECONDS
        return {
            "enabled": bool(self.storage.get_setting(
                "auto_discovery_enabled", True)),
            "running": running,
            "interval_seconds": interval,
            "last_run_at": self.storage.get_setting("last_discovery_at"),
            "last_summary": self.storage.get_setting(
                "last_discovery_summary", {}),
        }

    def maybe_start_auto_discovery(self, force: bool = False) -> bool:
        snapshot = self.discovery_snapshot()
        if not force and not snapshot["enabled"]:
            return False
        if not self.storage.list_accounts():
            return False
        if not force:
            last = snapshot.get("last_run_at")
            if last and time.time() - float(last) < snapshot["interval_seconds"]:
                return False
        with self._discovery_lock:
            if self._discovery_running:
                return False
            self._discovery_running = True
        t = threading.Thread(target=self._auto_discovery_worker, daemon=True)
        t.start()
        return True

    def _auto_discovery_worker(self) -> None:
        try:
            self.discover_all_account_groups()
        except Exception as e:
            self.storage.log(
                f"Auto discovery failed: {e}",
                level="error",
                category="discover",
            )
        finally:
            with self._discovery_lock:
                self._discovery_running = False

    def discover_account_groups_report(self, account_id: int,
                                       owned: bool = True) -> dict:
        row = self.storage.get_account(account_id)
        username = row["username"] if row else ""
        try:
            return self.discover_account_groups(account_id, owned=owned)
        except Exception as e:
            if row:
                self._record_discovery_error(account_id, username, e)
            return {
                "account_id": account_id,
                "username": username,
                "groups": 0,
                "projects": 0,
                "members": 0,
                "contexts": 0,
                "errors": [str(e)],
            }

    def _record_discovery_error(self, account_id: int, username: str,
                                error: Exception) -> None:
        text = str(error)
        self.storage.add_account_error(account_id, f"Discovery failed: {text}")
        if "account has been blocked" in text.lower():
            self.storage.set_account_status(account_id, "blocked")
            self.storage.set_account_available(account_id, False)
        self.storage.log(
            f"Discovery failed for {username}: {text}",
            level="error",
            category="discover",
        )

    def _ensure_group_contexts_for_members(self, group_id: int, group_path: str,
                                           project_slug: str) -> int:
        created = 0
        for member in self.storage.list_group_members(group_id):
            account_id = member.get("account_id")
            if not account_id:
                continue
            self.storage.add_context(account_id, group_path, project_slug)
            created += 1
        if created:
            self.storage.log(
                f"Ensured {created} context(s) for {group_path}/{project_slug}.",
                category="group",
            )
        return created

    def set_account_credit_status(self, account_id: int, status: str,
                                  credits_remaining: float | None = None,
                                  error: str | None = None) -> dict:
        allowed = {"unknown", "available", "low", "exhausted", "error"}
        if status not in allowed:
            raise ValueError(f"Invalid credit status: {status}")
        self.storage.set_account_credit_status(
            account_id, status, credits_remaining=credits_remaining, error=error)
        self.storage.log(
            f"Credit status for account {account_id}: {status}",
            category="credits",
        )
        row = self.storage.get_account(account_id)
        return self.storage._account_public(row)

    # -- context apply / switch --------------------------------------------
    def _spec_for_context(self, ctx: dict) -> ContextSpec:
        # Refresh OAuth tokens before creating direct GitLab API requests.
        token = self.ensure_fresh_token(ctx["account_id"])
        return ContextSpec(token=token, group_path=ctx["group_path"],
                           project_slug=ctx["project_slug"])

    def _direct_context_for_context(self, ctx: dict,
                                    spec: ContextSpec) -> DirectDuoContext:
        row = self.storage.get_account(ctx["account_id"])
        auth_type = (row["auth_type"] if row and "auth_type" in row.keys()
                     else "pat") or "pat"
        return DirectDuoContext(
            token=spec.token,
            auth_type=auth_type,
            group_path=ctx["group_path"],
            project_slug=ctx["project_slug"],
            base_url=self.base_url,
        )

    def _run_duo_backend(self, ctx: dict, spec: ContextSpec, model: str,
                         goal: str, runner=None,
                         existing_session_id: str | None = None
                         ) -> tuple[bool, str, str, str]:
        """Run a Duo request through the configured Duo backend.

        Unit tests should monkeypatch ``run_duo_direct`` to stay offline.
        """
        backend = self._duo_backend_for_runtime(runner)

        if backend in {"auto", "direct"}:
            direct_ctx = self._direct_context_for_context(ctx, spec)
            ok, out, err = run_duo_direct(
                direct_ctx,
                model,
                goal,
                self.workspace,
                timeout=config.DEFAULT_DUO_TIMEOUT_SECONDS,
                existing_session_id=existing_session_id,
                filesystem_scope=self.filesystem_scope,
            )
            return ok, out, err, "direct"

        return False, "", f"Unsupported Duo backend: {backend}", backend

    def _duo_backend_for_runtime(self, runner=None) -> str:
        return self._normalize_duo_backend(config.DEFAULT_DUO_BACKEND)

    @staticmethod
    def _normalize_duo_backend(value: str | None) -> str:
        aliases = {
            "": "direct",
            "direct": "direct",
            "auto": "auto",
        }
        return aliases.get(str(value or "").strip().lower(), "direct")

    def _duo_request_log_detail(self, backend: str, spec: ContextSpec,
                                model: str,
                                existing_session_id: str | None = None) -> str:
        return (
            "GitLab Duo workflow API "
            f"context={spec.group_path}/{spec.project_slug} model={model}"
        )

    def apply_context(self, context_id: int, runner=None) -> dict:
        if not self.workspace_ready():
            raise ValueError("Workspace not set. Select a workspace first.")
        ctx = self.storage.get_context(context_id)
        if not ctx:
            raise ValueError(f"Context {context_id} not found.")
        with self._lock:
            self.active_context_id = context_id
            self.status = STATUS_ACTIVE
        self.storage.log(
            "API context active: "
            f"{ctx['username']}@{ctx['group_path']}/{ctx['project_slug']}",
            category="apply",
        )
        return {"ok": True, "context_id": context_id, "status": self.status}

    def mark_current_unavailable(self) -> None:
        if self.active_context_id is not None:
            self.storage.set_context_available(self.active_context_id, False)

    def switch_to(self, context_id: int, runner=None) -> dict:
        self.status = STATUS_SWITCHING
        return self.apply_context(context_id, runner=runner)

    def switch_auto(self, runner=None) -> dict:
        """Mark current context unavailable and switch to the next one."""
        self.status = STATUS_SWITCHING
        self.mark_current_unavailable()
        contexts = self.storage.list_contexts()
        current = (self.storage.get_context(self.active_context_id)
                   if self.active_context_id else None)
        if current:
            # enrich with account_available
            acc = self.storage.get_account(current["account_id"])
            current["account_available"] = bool(acc["available"]) if acc else True
        try:
            nxt = select_next(contexts, current)
        except NoAvailableContext as e:
            self.status = STATUS_ERROR
            self.storage.log(str(e), level="error", category="switch")
            raise
        self.storage.log(
            f"Auto-switching to {nxt['username']}@{nxt['group_path']}/"
            f"{nxt['project_slug']}", category="switch")
        return self.apply_context(nxt["id"], runner=runner)

    def auto_start(self, runner=None) -> Optional[dict]:
        contexts = self.storage.list_contexts()
        first = select_first(contexts)
        if not first:
            return None
        return self.apply_context(first["id"], runner=runner)

    # -- OpenAI-compatible local API -> GitLab Duo API ---------------------
    def available_models(self) -> dict:
        model = config.DEFAULT_DUO_MODEL
        return {
            "object": "list",
            "data": [
                {
                    "id": model,
                    "object": "model",
                    "created": 0,
                    "owned_by": "gitlab-duo",
                }
            ],
        }

    def chat_completion(self, body: dict, runner=None,
                        context_runner=None) -> dict:
        """Run a Duo workflow from an OpenAI-style chat completion request."""
        if body.get("stream"):
            raise ValueError("Streaming is not supported yet. Send stream=false.")

        requested_model = body.get("model") or config.DEFAULT_DUO_MODEL
        model = self._duo_model_name(requested_model)
        goal = self._request_to_goal(body)
        if not goal.strip():
            raise ValueError("No prompt content found in request.")
        if not self.workspace_ready():
            raise ValueError("Workspace not set. Select a workspace first.")

        max_attempts = int(
            body.get("duomanager_max_attempts")
            or max(2, min(10, len(self.storage.list_contexts()) or 2))
        )
        last_error = None
        for attempt in range(max(1, max_attempts)):
            ctx = self._ensure_active_context(context_runner=context_runner)
            spec = self._spec_for_context(ctx)
            backend_for_log = self._duo_backend_for_runtime(runner)
            self.storage.log(
                "Running Duo API request via "
                f"{backend_for_log}: "
                + self._duo_request_log_detail(backend_for_log, spec, model),
                category="duo_api",
            )
            try:
                ok, out, err, backend_used = self._run_duo_backend(
                    ctx,
                    spec,
                    model,
                    goal,
                    runner=runner,
                )
            except Exception as e:
                ok, out, err, backend_used = False, "", str(e), "unknown"

            if ok:
                answer = extract_duo_answer(out, err)
                self.storage.log(
                    f"Duo API request completed via {backend_used}.",
                    category="duo_api")
                return self._openai_response(str(requested_model), answer)

            combined = f"{out}\n{err}".strip()
            last_error = combined or "Duo request failed."
            self.storage.log(
                f"Duo API request failed: {self._short_error(last_error)}",
                level="error", category="duo_api",
            )
            if attempt < max_attempts - 1 and self._looks_like_credit_failure(last_error):
                self._mark_context_credit_exhausted(ctx)
                self._select_next_context_record()
                continue
            break

        raise ValueError(f"Duo request failed: {self._short_error(last_error)}")

    def anthropic_message(self, body: dict, runner=None,
                          headers: dict | None = None,
                          context_runner=None) -> dict:
        """Run Duo from an Anthropic Messages API request."""
        requested_model = body.get("model") or config.DEFAULT_DUO_MODEL
        # Claude Code uses a small side request to generate a session title.
        # Do not spend a Duo run on that bookkeeping call.
        if str(requested_model).startswith("api45/"):
            return self._anthropic_response(str(requested_model), "DuoManager")

        model = self._duo_model_name(requested_model)
        goal = self._anthropic_request_to_duo_goal(body)
        if not goal.strip():
            raise ValueError("No prompt content found in request.")
        if not self.workspace_ready():
            raise ValueError("Workspace not set. Select a workspace first.")

        max_attempts = int(
            body.get("duomanager_max_attempts")
            or max(2, min(10, len(self.storage.list_contexts()) or 2))
        )
        session_key = self._anthropic_session_key(body, headers)
        last_error = None
        for attempt in range(max(1, max_attempts)):
            ctx = self._ensure_active_context(context_runner=context_runner)
            spec = self._spec_for_context(ctx)
            existing_session_id = (
                self.storage.get_duo_session(session_key, ctx["id"])
                if session_key else None
            )
            goal = self._anthropic_request_to_duo_goal(
                body, latest_only=bool(existing_session_id))
            backend_for_log = self._duo_backend_for_runtime(runner)
            self.storage.log(
                "Running Anthropic-compatible Duo request via "
                f"{backend_for_log}: "
                + self._duo_request_log_detail(
                    backend_for_log,
                    spec,
                    model,
                    existing_session_id=existing_session_id,
                ),
                category="duo_api",
            )
            try:
                ok, out, err, backend_used = self._run_duo_backend(
                    ctx,
                    spec,
                    model,
                    goal,
                    runner=runner,
                    existing_session_id=existing_session_id,
                )
            except Exception as e:
                ok, out, err, backend_used = False, "", str(e), "unknown"

            if ok:
                if session_key and not existing_session_id:
                    duo_session_id = extract_duo_session_id(out, err)
                    if duo_session_id:
                        self.storage.set_duo_session(
                            session_key, ctx["id"], duo_session_id)
                        self.storage.log(
                            f"Saved Duo workflow session {duo_session_id} "
                            f"for Claude session.",
                            category="duo_api")
                answer = extract_duo_answer(out, err)
                self.storage.log(
                    "Anthropic-compatible Duo request completed "
                    f"via {backend_used}.",
                    category="duo_api")
                return self._anthropic_response(str(requested_model), answer)

            combined = f"{out}\n{err}".strip()
            last_error = combined or "Duo request failed."
            self.storage.log(
                f"Anthropic-compatible Duo request failed: "
                f"{self._short_error(last_error)}",
                level="error", category="duo_api",
            )
            if attempt < max_attempts - 1 and self._looks_like_credit_failure(last_error):
                self._mark_context_credit_exhausted(ctx)
                self._select_next_context_record()
                continue
            break

        raise ValueError(f"Duo request failed: {self._short_error(last_error)}")

    def _ensure_active_context(self, context_runner=None) -> dict:
        if self.active_context_id is None:
            first = self._select_first_context_with_refresh()
            if not first:
                raise ValueError(
                    "No available context after GitLab discovery refresh. "
                    "Add a group with a project first.")
            with self._lock:
                self.active_context_id = first["id"]
                self.status = STATUS_ACTIVE
            self.storage.log(
                "Selected API context without running local scripts: "
                f"{first['username']}@{first['group_path']}/"
                f"{first['project_slug']}",
                category="duo_api",
            )
        elif self.status != STATUS_ACTIVE:
            with self._lock:
                self.status = STATUS_ACTIVE
        ctx = self.storage.get_context(self.active_context_id)
        if not ctx:
            raise ValueError("Active context is missing.")
        return ctx

    def _select_first_context_with_refresh(self) -> dict | None:
        first = select_first(self.storage.list_contexts())
        if first:
            return first
        self.storage.log(
            "No available API context in local cache; refreshing GitLab "
            "discovery before failing.",
            category="discover",
        )
        try:
            self.discover_all_account_groups()
        except Exception as exc:  # noqa: BLE001 - selection should surface cleanly
            self.storage.log(
                f"Discovery refresh before context selection failed: {exc}",
                level="error",
                category="discover",
            )
        return select_first(self.storage.list_contexts())

    def _select_next_context_record(self) -> dict:
        contexts = self.storage.list_contexts()
        current = (self.storage.get_context(self.active_context_id)
                   if self.active_context_id else None)
        if current:
            acc = self.storage.get_account(current["account_id"])
            current["account_available"] = bool(acc["available"]) if acc else True
        try:
            nxt = select_next(contexts, current)
        except NoAvailableContext:
            self.storage.log(
                "No next API context in local cache; refreshing GitLab "
                "discovery before failing.",
                category="discover",
            )
            try:
                self.discover_all_account_groups()
            except Exception as exc:  # noqa: BLE001
                self.storage.log(
                    f"Discovery refresh before context switch failed: {exc}",
                    level="error",
                    category="discover",
                )
            contexts = self.storage.list_contexts()
            current = (self.storage.get_context(self.active_context_id)
                       if self.active_context_id else None)
            if current:
                acc = self.storage.get_account(current["account_id"])
                current["account_available"] = (
                    bool(acc["available"]) if acc else True
                )
            nxt = select_next(contexts, current)
        with self._lock:
            self.active_context_id = nxt["id"]
            self.status = STATUS_ACTIVE
        self.storage.log(
            "Selected next API context without running local scripts: "
            f"{nxt['username']}@{nxt['group_path']}/{nxt['project_slug']}",
            category="duo_api",
        )
        return nxt

    def _mark_context_credit_exhausted(self, ctx: dict) -> None:
        self.storage.set_context_available(ctx["id"], False)
        self.storage.set_account_credit_status(
            ctx["account_id"], "exhausted", credits_remaining=0,
            error="Duo request reported a quota/credit/limit failure.")

    @staticmethod
    def _looks_like_credit_failure(text: str | None) -> bool:
        text = (text or "").lower()
        needles = (
            "quota exceeded", "resource exhausted", "insufficient credits",
            "insufficient gitlab credits", "purchase more credits",
            "credits exhausted", "credit limit", "limit exceeded",
            "usage_quota_exceeded", "402", "429", "too many requests",
        )
        return any(n in text for n in needles)

    @staticmethod
    def _looks_like_duo_transport_failure(text: str | None) -> bool:
        text = (text or "").lower()
        needles = (
            "duo websocket reconnect failed",
            "duo websocket receive failed",
            "connection to remote host was lost",
            "websocket connection",
        )
        return any(n in text for n in needles)

    @staticmethod
    def _short_error(text: str | None, max_len: int = 600) -> str:
        text = (text or "").strip()
        if len(text) <= max_len:
            return text
        return text[:max_len] + "..."

    @staticmethod
    def _request_to_goal(body: dict) -> str:
        if body.get("goal"):
            return str(body["goal"])
        if body.get("prompt"):
            return str(body["prompt"])
        messages = body.get("messages") or []
        parts = []
        for msg in messages:
            role = msg.get("role", "user")
            content = Service._message_content_to_text(msg.get("content", ""))
            if content:
                parts.append(f"{role}: {content}")
        return "\n\n".join(parts)

    @staticmethod
    def _anthropic_request_to_duo_goal(body: dict,
                                       latest_only: bool = False) -> str:
        if body.get("goal"):
            return str(body["goal"])
        if body.get("prompt"):
            return str(body["prompt"])
        messages = body.get("messages") or []
        if latest_only:
            latest = Service._latest_user_message_text(messages)
            if latest:
                return (
                    "Use the existing Duo workflow session context. "
                    "Answer the latest user message:\n\n" + latest)
        parts = []
        for msg in messages:
            role = msg.get("role", "user")
            if role == "system":
                continue
            content = Service._message_content_to_text(msg.get("content", ""))
            if content.strip():
                parts.append(f"{role}: {content.strip()}")
        if parts:
            return (
                "Conversation context follows from oldest to newest. "
                "Use it to answer the latest user message.\n\n"
                + "\n\n".join(parts)
            )
        return Service._request_to_goal(body)

    @staticmethod
    def _latest_user_message_text(messages: list) -> str:
        for msg in reversed(messages):
            if not isinstance(msg, dict) or msg.get("role") != "user":
                continue
            content = Service._message_content_to_text(msg.get("content", ""))
            if content.strip():
                return content.strip()
        return ""

    @staticmethod
    def _anthropic_session_key(body: dict, headers: dict | None = None) -> str:
        headers = headers or {}
        lower_headers = {}
        try:
            lower_headers = {str(k).lower(): v for k, v in headers.items()}
        except AttributeError:
            lower_headers = {}

        def versioned(kind: str, value: str) -> str:
            return f"{DUO_SESSION_KEY_VERSION}:{kind}:{value}"

        def h(name: str) -> str:
            value = lower_headers.get(name.lower())
            return str(value or "").strip()

        for name in (
            "x-claude-code-session-id",
            "x-opencode-session",
            "x-session-affinity",
            "x-conversation-id",
        ):
            value = h(name)
            if value:
                return versioned("h", value)

        for key in (
            "prompt_cache_key", "promptCacheKey", "conversation_id",
            "conversationId", "thread_id", "threadId", "session_id",
            "sessionId",
        ):
            value = body.get(key)
            if value:
                return versioned("b", str(value))
        metadata = body.get("metadata")
        if isinstance(metadata, dict):
            for key in ("session_id", "conversation_id"):
                value = metadata.get(key)
                if value:
                    return versioned("m", str(value))

        return ""

    @staticmethod
    def _duo_model_name(model: str) -> str:
        model = str(model or config.DEFAULT_DUO_MODEL)
        aliases = {
            "claude-opus-4.8": "claude_opus_4_8",
            "claude_opus_4_8": "claude_opus_4_8",
        }
        return aliases.get(model, model.replace("-", "_").replace(".", "_"))

    @staticmethod
    def _message_content_to_text(content) -> str:
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            chunks = []
            for item in content:
                if isinstance(item, dict):
                    if item.get("type") == "text":
                        chunks.append(str(item.get("text", "")))
                    elif "text" in item:
                        chunks.append(str(item.get("text", "")))
                else:
                    chunks.append(str(item))
            return "\n".join(c for c in chunks if c)
        return str(content)

    @staticmethod
    def _openai_response(model: str, content: str) -> dict:
        return {
            "id": "chatcmpl-" + uuid.uuid4().hex,
            "object": "chat.completion",
            "created": int(time.time()),
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "message": {"role": "assistant", "content": content},
                    "finish_reason": "stop",
                }
            ],
            "usage": {
                "prompt_tokens": 0,
                "completion_tokens": 0,
                "total_tokens": 0,
            },
        }

    @staticmethod
    def _anthropic_response(model: str, content: str) -> dict:
        return {
            "id": "msg_" + uuid.uuid4().hex,
            "type": "message",
            "role": "assistant",
            "model": model,
            "content": [{"type": "text", "text": content}],
            "stop_reason": "end_turn",
            "stop_sequence": None,
            "usage": {"input_tokens": 0, "output_tokens": 0},
        }

    # -- status snapshot ----------------------------------------------------
    def status_snapshot(self, host: str, port: int) -> dict:
        self.maybe_start_auto_discovery()
        active = (self.storage.get_context(self.active_context_id)
                  if self.active_context_id else None)
        active_username = None
        if active:
            acc = self.storage.get_account(active["account_id"])
            active_username = acc["username"] if acc else None
        return {
            "workspace": self.workspace,
            "workspace_ready": self.workspace_ready(),
            "local_api_url": f"http://{host}:{port}",
            "status": self.status,
            "active_account": active_username,
            "active_group": active["group_path"] if active else None,
            "active_project": active["project_slug"] if active else None,
            "gitlab_url": self.base_url,
            "duo_backend": config.DEFAULT_DUO_BACKEND,
            "filesystem": self.filesystem_snapshot(),
            "filesystem_scope": self.filesystem_scope,
            "discovery": self.discovery_snapshot(),
        }
