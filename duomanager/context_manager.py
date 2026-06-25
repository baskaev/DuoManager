"""Active context selection and switching logic.

Selection rules when the current context becomes unavailable:
1. Try other users (accounts) in the SAME group/project.
2. Otherwise move to the next available group/project.
3. If nothing is available, raise NoAvailableContext so the UI can show
   a clear error.

This module is pure logic over context dicts to keep it easily testable.
A context dict has at least: id, account_id, group_path, project_slug,
available, account_available, username.
"""

from __future__ import annotations

from typing import Optional


class NoAvailableContext(Exception):
    pass


def _usable(ctx: dict) -> bool:
    return bool(ctx.get("available", 1)) and bool(ctx.get("account_available", 1))


def select_first(contexts: list[dict]) -> Optional[dict]:
    for ctx in contexts:
        if _usable(ctx):
            return ctx
    return None


def select_next(contexts: list[dict], current: Optional[dict]) -> dict:
    """Pick the next usable context after the current one is unavailable.

    Preference order:
      1. A usable context in the same (group_path, project_slug) but a
         different account.
      2. Any other usable context (different group/project), preserving the
         list ordering for determinism.
    """
    usable = [c for c in contexts if _usable(c)]
    if not usable:
        raise NoAvailableContext(
            "No available context: all tokens/groups/projects are unavailable.")

    if current is not None:
        cur_id = current.get("id")
        same_gp = [
            c for c in usable
            if c.get("group_path") == current.get("group_path")
            and c.get("project_slug") == current.get("project_slug")
            and c.get("id") != cur_id
            and c.get("account_id") != current.get("account_id")
        ]
        if same_gp:
            return same_gp[0]

        # Next group/project: first usable that differs in group/project.
        other = [
            c for c in usable
            if (c.get("group_path"), c.get("project_slug"))
            != (current.get("group_path"), current.get("project_slug"))
        ]
        if other:
            return other[0]

        # Only remaining option: any usable that is not the current id.
        remaining = [c for c in usable if c.get("id") != cur_id]
        if remaining:
            return remaining[0]
        raise NoAvailableContext(
            "No alternative context available after the current one failed.")

    return usable[0]
