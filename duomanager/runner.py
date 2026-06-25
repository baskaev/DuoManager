"""Helpers for Duo workflow response parsing."""

from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass
class ContextSpec:
    token: str
    group_path: str
    project_slug: str


def extract_duo_session_id(stdout: str, stderr: str = "",
                           extra_text: str = "") -> str | None:
    text = "\n".join(t for t in (stdout, stderr, extra_text) if t)
    patterns = (
        r'\[SessionManager\]\s+Created session:\s*(\d+)',
        r'Created new workflow:\s*(\d+)',
        r'"workflowId"\s*:\s*"?(\d+)"?',
        r'"existingWorkflowId"\s*:\s*"?(\d+)"?',
        r'\[DuoWorkflowNodeExecutor\]\[(\d+)\]',
    )
    for pattern in patterns:
        match = re.search(pattern, text)
        if match:
            return match.group(1)
    return None


def extract_duo_answer(stdout: str, stderr: str = "") -> str:
    """Extract assistant text from a direct Duo workflow JSON payload.

    Direct workflow responses are represented as JSON-ish text containing
    ``"content": "..."``. When that cannot be found, return the tail of the
    provided text for a clear error/debug surface.
    """
    text = stdout or ""
    matches = re.findall(r'"content"\s*:\s*"((?:\\.|[^"\\])*)"', text)
    if matches:
        import json

        decoded = []
        for m in matches:
            try:
                decoded.append(json.loads(f'"{m}"'))
            except json.JSONDecodeError:
                decoded.append(m)
        if decoded:
            return decoded[-1].strip()

    combined = (stdout or "").strip()
    if not combined:
        combined = (stderr or "").strip()
    if not combined:
        return ""
    lines = [line for line in combined.splitlines() if line.strip()]
    return "\n".join(lines[-80:]).strip()
