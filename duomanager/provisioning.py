"""Provisioning: create groups/subgroups, projects and members idempotently.

For each account:
  - create up to MAX_GROUPS_PER_ACCOUNT groups (or subgroups under a
    configured parent group path when top-level creation is unavailable),
  - create one project per group,
  - add all known team accounts as members,
  - persist groups/projects/members/contexts to SQLite.

Re-running does not create duplicates: existing GitLab resources are
detected via find_group/find_project, and DB upserts are idempotent.
"""

from __future__ import annotations

import re

from .config import MAX_GROUPS_PER_ACCOUNT
from .gitlab_client import GitLabClient, GitLabError
from .storage import Storage


def slugify(value: str) -> str:
    value = value.lower()
    value = re.sub(r"[^a-z0-9]+", "-", value).strip("-")
    return value or "duo"


def group_path_for(username: str, index: int, parent_path: str | None) -> str:
    base = f"{slugify(username)}-duo-{index}"
    if parent_path:
        return f"{parent_path.strip('/')}/{base}"
    return base


def provision_account(storage: Storage, account: dict, all_accounts: list[dict],
                      base_url: str, parent_group_path: str | None = None,
                      max_groups: int = MAX_GROUPS_PER_ACCOUNT,
                      client_factory=GitLabClient, service=None) -> dict:
    """Provision groups/projects/members for one account.

    ``account`` is a public dict (token masked). The plaintext token is
    fetched internally from storage for API calls only.

    Each account uses its own auth type (PAT vs OAuth). When a ``service`` is
    provided, OAuth tokens are refreshed before use so provisioning never runs
    with an expired access token.
    """
    account_id = account["id"]
    auth_type = (account.get("auth_type") or "pat")
    if service is not None and auth_type == "oauth":
        token = service.ensure_fresh_token(account_id)
    else:
        token = storage.get_account_token(account_id)
    client = client_factory(token, base_url=base_url, auth_type=auth_type)

    parent_id = None
    if parent_group_path:
        parent = client.find_group(parent_group_path)
        if parent:
            parent_id = parent["id"]
        else:
            storage.log(
                f"Parent group '{parent_group_path}' not found for "
                f"{account['username']}; will attempt top-level groups.",
                level="warn", category="provision")

    summary = {"account": account["username"], "groups": [], "errors": []}

    for i in range(1, max_groups + 1):
        path_leaf = f"{slugify(account['username'])}-duo-{i}"
        full_path = group_path_for(account["username"], i, parent_group_path)
        name = f"{account['username']} Duo {i}"
        try:
            existing = client.find_group(full_path)
            if existing:
                gid = existing["id"]
            else:
                created = client.create_group(name, path_leaf, parent_id=parent_id)
                gid = created["id"]
                full_path = created.get("full_path", full_path)
            group_row_id = storage.add_group(account_id, full_path, name,
                                              gitlab_group_id=gid, status="ready")
        except GitLabError as e:
            msg = f"Group '{full_path}' failed: {e.message}"
            storage.add_account_error(account_id, msg)
            storage.log(msg, level="error", category="provision")
            summary["errors"].append(msg)
            continue

        # Project (one per group)
        project_slug = f"{path_leaf}-project"
        project_full = f"{full_path}/{project_slug}"
        try:
            existing_p = client.find_project(project_full)
            if existing_p:
                pid = existing_p["id"]
            else:
                created_p = client.create_project(project_slug, gid, path=project_slug)
                pid = created_p["id"]
            storage.add_project(group_row_id, project_slug,
                                gitlab_project_id=pid, status="ready")
            storage.add_context(account_id, full_path, project_slug)
        except GitLabError as e:
            msg = f"Project '{project_full}' failed: {e.message}"
            storage.add_account_error(account_id, msg)
            storage.log(msg, level="error", category="provision")
            summary["errors"].append(msg)

        # Members: add all team accounts (idempotent)
        for member in all_accounts:
            uid = member.get("gitlab_user_id")
            if not uid:
                continue
            try:
                client.add_group_member(gid, uid)
                storage.add_member(group_row_id, member["id"], status="ready")
            except GitLabError as e:
                msg = (f"Add member {member['username']} to {full_path} "
                       f"failed: {e.message}")
                storage.add_account_error(account_id, msg)
                storage.log(msg, level="error", category="provision")
                summary["errors"].append(msg)

        summary["groups"].append(full_path)

    storage.log(f"Provisioned {len(summary['groups'])} group(s) for "
                f"{account['username']}.", category="provision")
    return summary


def provision_all(storage: Storage, base_url: str,
                  parent_group_path: str | None = None,
                  client_factory=GitLabClient, service=None) -> list[dict]:
    accounts = storage.list_accounts()
    results = []
    for acc in accounts:
        if not acc["available"]:
            continue
        results.append(
            provision_account(storage, acc, accounts, base_url,
                              parent_group_path=parent_group_path,
                              client_factory=client_factory, service=service))
    return results
