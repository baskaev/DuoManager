"""Configuration and persisted application settings.

Settings are stored in SQLite (see storage.py). This module defines
defaults and the application data directory.
"""

from __future__ import annotations

import os

APP_NAME = "DuoManager"

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 8787

DEFAULT_DUO_MODEL = os.environ.get(
    "DUOMANAGER_DUO_MODEL", "claude_opus_4_8"
)

DEFAULT_DUO_TIMEOUT_SECONDS = int(os.environ.get(
    "DUOMANAGER_DUO_TIMEOUT_SECONDS", "3600"
))

DEFAULT_SSE_HEARTBEAT_SECONDS = float(os.environ.get(
    "DUOMANAGER_SSE_HEARTBEAT_SECONDS", "5"
))

DEFAULT_INPUT_REQUIRED_SETTLE_SECONDS = float(os.environ.get(
    "DUOMANAGER_INPUT_REQUIRED_SETTLE_SECONDS", "2"
))

DEFAULT_WS_KEEPALIVE_SECONDS = float(os.environ.get(
    "DUOMANAGER_WS_KEEPALIVE_SECONDS", "15"
))

DEFAULT_WS_RECONNECT_ATTEMPTS = int(os.environ.get(
    "DUOMANAGER_WS_RECONNECT_ATTEMPTS", "5"
))

DEFAULT_WS_RECONNECT_BACKOFF_SECONDS = float(os.environ.get(
    "DUOMANAGER_WS_RECONNECT_BACKOFF_SECONDS", "0.5"
))

DEFAULT_DIRECT_TRACE = os.environ.get(
    "DUOMANAGER_DIRECT_TRACE", "0"
).lower() in {"1", "true", "yes", "on"}

# How /v1 chat requests are sent to GitLab Duo.
# - direct / auto: direct REST/WebSocket workflow API only (default)
DEFAULT_DUO_BACKEND = os.environ.get("DUOMANAGER_DUO_BACKEND", "direct").lower()

DEFAULT_DUO_CLIENT_VERSION = os.environ.get(
    "DUOMANAGER_DUO_CLIENT_VERSION", "8.103.0"
)

# Local filesystem scope exposed to the direct Duo action bridge:
# - workspace: read/write only inside selected workspace
# - desktop: read selected workspace + user's Desktop, write only workspace
# - all: read/write across the full local filesystem
DEFAULT_FILESYSTEM_SCOPE = os.environ.get(
    "DUOMANAGER_FILESYSTEM_SCOPE", "workspace"
).lower()

# Periodic GitLab group/project/member discovery. The server starts discovery
# lazily from API/UI traffic, so normal UI refreshes do not block.
DEFAULT_DISCOVERY_INTERVAL_SECONDS = int(os.environ.get(
    "DUOMANAGER_DISCOVERY_INTERVAL_SECONDS", "900"
))

# GitLab base URL (SaaS by default).
DEFAULT_GITLAB_URL = os.environ.get("DUOMANAGER_GITLAB_URL", "https://gitlab.com")

# Max groups to provision per account.
MAX_GROUPS_PER_ACCOUNT = 5

# OAuth defaults (GitLab application credentials must be supplied by the user).
# These are NEVER real secrets in source; the user configures them at runtime.
DEFAULT_OAUTH_SCOPE = "api"
DEFAULT_OAUTH_REDIRECT = f"http://{DEFAULT_HOST}:{DEFAULT_PORT}/oauth/callback"


def data_dir() -> str:
    """Return the application data directory, creating it if needed."""
    base = os.environ.get("DUOMANAGER_DATA_DIR")
    if not base:
        if os.name == "nt":
            base = os.path.join(os.environ.get("APPDATA", os.path.expanduser("~")),
                                APP_NAME)
        else:
            base = os.path.join(os.path.expanduser("~"), ".duomanager")
    os.makedirs(base, exist_ok=True)
    return base


def db_path() -> str:
    return os.path.join(data_dir(), "duomanager.sqlite3")
