"""SQLite persistence for DuoManager.

Tables:
- settings(key, value)
- accounts: GitLab team accounts (token stored encrypted)
- groups: provisioned groups/subgroups per account
- projects: one project per group
- members: membership records (idempotent)
- contexts: usable (account/token + group path + project slug) tuples
- logs: switch/apply/provision/error history

Tokens are stored only in encrypted form via TokenVault. The plaintext
token is exposed only internally when creating GitLab API requests; it is
never returned by the API and never logged.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from typing import Any, Optional

from .security import TokenVault, mask_token


SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS accounts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    username      TEXT UNIQUE NOT NULL,
    gitlab_user_id INTEGER,
    token_enc     TEXT NOT NULL,
    token_status  TEXT DEFAULT 'unknown',
    available     INTEGER DEFAULT 1,
    source        TEXT DEFAULT 'manual',
    auth_type     TEXT DEFAULT 'pat',
    refresh_token_enc TEXT,
    expires_at    REAL,
    credit_status TEXT DEFAULT 'unknown',
    credits_remaining REAL,
    last_credit_check_at REAL,
    last_credit_error TEXT,
    error_history TEXT DEFAULT '[]',
    created_at    REAL
);

CREATE TABLE IF NOT EXISTS groups (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    owner_account_id INTEGER NOT NULL,
    gitlab_group_id  INTEGER,
    group_path    TEXT NOT NULL,
    name          TEXT,
    status        TEXT DEFAULT 'pending',
    member_count  INTEGER DEFAULT 0,
    last_synced_at REAL,
    last_error    TEXT,
    created_at    REAL,
    UNIQUE(owner_account_id, group_path)
);

CREATE TABLE IF NOT EXISTS projects (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id      INTEGER NOT NULL,
    gitlab_project_id INTEGER,
    project_slug  TEXT NOT NULL,
    status        TEXT DEFAULT 'pending',
    created_at    REAL,
    UNIQUE(group_id, project_slug)
);

CREATE TABLE IF NOT EXISTS members (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id    INTEGER NOT NULL,
    account_id  INTEGER NOT NULL,
    status      TEXT DEFAULT 'pending',
    created_at  REAL,
    UNIQUE(group_id, account_id)
);

CREATE TABLE IF NOT EXISTS group_members (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    group_id        INTEGER NOT NULL,
    gitlab_user_id  INTEGER,
    username        TEXT,
    name            TEXT,
    state           TEXT,
    access_level    INTEGER,
    account_id      INTEGER,
    last_seen_at    REAL,
    UNIQUE(group_id, gitlab_user_id)
);

CREATE TABLE IF NOT EXISTS contexts (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id    INTEGER NOT NULL,
    group_path    TEXT NOT NULL,
    project_slug  TEXT NOT NULL,
    available     INTEGER DEFAULT 1,
    created_at    REAL,
    UNIQUE(account_id, group_path, project_slug)
);

CREATE TABLE IF NOT EXISTS logs (
    id        INTEGER PRIMARY KEY AUTOINCREMENT,
    ts        REAL,
    level     TEXT,
    category  TEXT,
    message   TEXT
);

CREATE TABLE IF NOT EXISTS duo_sessions (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    session_key    TEXT NOT NULL,
    context_id     INTEGER NOT NULL,
    duo_session_id TEXT NOT NULL,
    created_at     REAL,
    updated_at     REAL,
    UNIQUE(session_key, context_id)
);
"""


class Storage:
    def __init__(self, path: str, vault: Optional[TokenVault] = None):
        self.path = path
        self.vault = vault or TokenVault()
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.executescript(SCHEMA)
        self._conn.commit()
        self._migrate()

    # -- migrations ---------------------------------------------------------
    def _migrate(self) -> None:
        """Apply backward-compatible schema migrations.

        ``CREATE TABLE IF NOT EXISTS`` does not add columns to a pre-existing
        table, so older databases must be upgraded explicitly. Each ADD COLUMN
        is guarded so re-running is safe and existing data is preserved.
        """
        with self._lock:
            cols = {
                r["name"]
                for r in self._conn.execute("PRAGMA table_info(accounts)").fetchall()
            }
            additions = [
                ("auth_type", "TEXT DEFAULT 'pat'"),
                ("refresh_token_enc", "TEXT"),
                ("expires_at", "REAL"),
                ("credit_status", "TEXT DEFAULT 'unknown'"),
                ("credits_remaining", "REAL"),
                ("last_credit_check_at", "REAL"),
                ("last_credit_error", "TEXT"),
            ]
            for name, decl in additions:
                if name not in cols:
                    self._conn.execute(
                        f"ALTER TABLE accounts ADD COLUMN {name} {decl}")
            group_cols = {
                r["name"]
                for r in self._conn.execute("PRAGMA table_info(groups)").fetchall()
            }
            group_additions = [
                ("member_count", "INTEGER DEFAULT 0"),
                ("last_synced_at", "REAL"),
                ("last_error", "TEXT"),
            ]
            for name, decl in group_additions:
                if name not in group_cols:
                    self._conn.execute(
                        f"ALTER TABLE groups ADD COLUMN {name} {decl}")
            self._conn.execute(
                "CREATE TABLE IF NOT EXISTS duo_sessions ("
                "id INTEGER PRIMARY KEY AUTOINCREMENT,"
                "session_key TEXT NOT NULL,"
                "context_id INTEGER NOT NULL,"
                "duo_session_id TEXT NOT NULL,"
                "created_at REAL,"
                "updated_at REAL,"
                "UNIQUE(session_key, context_id))")
            self._conn.commit()

    def close(self):
        with self._lock:
            self._conn.close()

    # -- low level ----------------------------------------------------------
    def _exec(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self._lock:
            cur = self._conn.execute(sql, params)
            self._conn.commit()
            return cur

    def _query(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return list(self._conn.execute(sql, params).fetchall())

    # -- settings -----------------------------------------------------------
    def set_setting(self, key: str, value: Any) -> None:
        self._exec(
            "INSERT INTO settings(key, value) VALUES(?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
            (key, json.dumps(value)),
        )

    def get_setting(self, key: str, default: Any = None) -> Any:
        rows = self._query("SELECT value FROM settings WHERE key=?", (key,))
        if not rows:
            return default
        return json.loads(rows[0]["value"])

    # -- accounts -----------------------------------------------------------
    def add_account(self, username: str, token: str, gitlab_user_id: int | None = None,
                    source: str = "manual", token_status: str = "valid",
                    auth_type: str = "pat", refresh_token: str | None = None,
                    expires_at: float | None = None) -> int:
        token_enc = self.vault.encrypt(token)
        refresh_enc = self.vault.encrypt(refresh_token) if refresh_token else None
        self._exec(
            "INSERT INTO accounts(username, gitlab_user_id, token_enc, token_status, "
            "available, source, auth_type, refresh_token_enc, expires_at, "
            "error_history, created_at) "
            "VALUES(?,?,?,?,1,?,?,?,?,?,?) "
            "ON CONFLICT(username) DO UPDATE SET "
            "token_enc=excluded.token_enc, gitlab_user_id=excluded.gitlab_user_id, "
            "token_status=excluded.token_status, source=excluded.source, "
            "auth_type=excluded.auth_type, "
            "refresh_token_enc=excluded.refresh_token_enc, "
            "expires_at=excluded.expires_at",
            (username, gitlab_user_id, token_enc, token_status, source,
             auth_type, refresh_enc, expires_at, "[]", time.time()),
        )
        rows = self._query("SELECT id FROM accounts WHERE username=?", (username,))
        return rows[0]["id"]

    def get_account(self, account_id: int) -> Optional[sqlite3.Row]:
        rows = self._query("SELECT * FROM accounts WHERE id=?", (account_id,))
        return rows[0] if rows else None

    def get_account_token(self, account_id: int) -> Optional[str]:
        """Internal use only. Returns plaintext token. Never expose via API."""
        row = self.get_account(account_id)
        if not row:
            return None
        return self.vault.decrypt(row["token_enc"])

    def get_account_refresh_token(self, account_id: int) -> Optional[str]:
        """Internal use only. Returns plaintext refresh token, if any.

        Never expose via API and never log the returned value.
        """
        row = self.get_account(account_id)
        if not row:
            return None
        enc = row["refresh_token_enc"]
        if not enc:
            return None
        return self.vault.decrypt(enc)

    def update_account_tokens(self, account_id: int, token: str,
                              refresh_token: str | None = None,
                              expires_at: float | None = None,
                              token_status: str = "valid") -> None:
        """Persist refreshed OAuth tokens. Stores only encrypted forms."""
        token_enc = self.vault.encrypt(token)
        refresh_enc = (self.vault.encrypt(refresh_token)
                       if refresh_token else None)
        if refresh_token:
            self._exec(
                "UPDATE accounts SET token_enc=?, refresh_token_enc=?, "
                "expires_at=?, token_status=? WHERE id=?",
                (token_enc, refresh_enc, expires_at, token_status, account_id))
        else:
            # Preserve existing refresh token when the endpoint omits one.
            self._exec(
                "UPDATE accounts SET token_enc=?, expires_at=?, "
                "token_status=? WHERE id=?",
                (token_enc, expires_at, token_status, account_id))

    def list_accounts(self) -> list[dict]:
        rows = self._query("SELECT * FROM accounts ORDER BY id")
        return [self._account_public(r) for r in rows]

    def _account_public(self, row: sqlite3.Row) -> dict:
        """Public dict: token masked, never plaintext."""
        return {
            "id": row["id"],
            "username": row["username"],
            "gitlab_user_id": row["gitlab_user_id"],
            "token_masked": mask_token(self.vault.decrypt(row["token_enc"])),
            "token_status": row["token_status"],
            "available": bool(row["available"]),
            "source": row["source"],
            "auth_type": (row["auth_type"] if "auth_type" in row.keys()
                          else "pat") or "pat",
            "expires_at": (row["expires_at"] if "expires_at" in row.keys()
                           else None),
            "credit_status": (row["credit_status"]
                              if "credit_status" in row.keys()
                              else "unknown") or "unknown",
            "credits_remaining": (row["credits_remaining"]
                                  if "credits_remaining" in row.keys()
                                  else None),
            "last_credit_check_at": (row["last_credit_check_at"]
                                     if "last_credit_check_at" in row.keys()
                                     else None),
            "last_credit_error": (row["last_credit_error"]
                                  if "last_credit_error" in row.keys()
                                  else None),
            "error_history": json.loads(row["error_history"] or "[]"),
        }

    def set_account_available(self, account_id: int, available: bool) -> None:
        self._exec("UPDATE accounts SET available=? WHERE id=?",
                   (1 if available else 0, account_id))

    def set_account_status(self, account_id: int, status: str) -> None:
        self._exec("UPDATE accounts SET token_status=? WHERE id=?",
                   (status, account_id))

    def set_account_credit_status(self, account_id: int, status: str,
                                  credits_remaining: float | None = None,
                                  error: str | None = None) -> None:
        self._exec(
            "UPDATE accounts SET credit_status=?, credits_remaining=?, "
            "last_credit_check_at=?, last_credit_error=? WHERE id=?",
            (status, credits_remaining, time.time(), error, account_id),
        )

    def add_account_error(self, account_id: int, message: str) -> None:
        row = self.get_account(account_id)
        if not row:
            return
        history = json.loads(row["error_history"] or "[]")
        history.append({"ts": time.time(), "message": message})
        history = history[-50:]
        self._exec("UPDATE accounts SET error_history=? WHERE id=?",
                   (json.dumps(history), account_id))

    # -- groups -------------------------------------------------------------
    def add_group(self, owner_account_id: int, group_path: str, name: str,
                  gitlab_group_id: int | None = None, status: str = "pending") -> int:
        self._exec(
            "INSERT INTO groups(owner_account_id, gitlab_group_id, group_path, name, "
            "status, created_at) VALUES(?,?,?,?,?,?) "
            "ON CONFLICT(owner_account_id, group_path) DO UPDATE SET "
            "gitlab_group_id=excluded.gitlab_group_id, "
            "name=excluded.name, status=excluded.status",
            (owner_account_id, gitlab_group_id, group_path, name, status, time.time()),
        )
        rows = self._query(
            "SELECT id FROM groups WHERE owner_account_id=? AND group_path=?",
            (owner_account_id, group_path))
        return rows[0]["id"]

    def list_groups(self) -> list[dict]:
        rows = self._query(
            "SELECT g.*, a.username AS owner_username, "
            "COALESCE(g.member_count, COUNT(gm.id)) AS member_count "
            "FROM groups g "
            "LEFT JOIN accounts a ON a.id = g.owner_account_id "
            "LEFT JOIN group_members gm ON gm.group_id = g.id "
            "GROUP BY g.id ORDER BY g.id")
        return [dict(r) for r in rows]

    def get_group(self, group_id: int) -> Optional[dict]:
        rows = self._query("SELECT * FROM groups WHERE id=?", (group_id,))
        return dict(rows[0]) if rows else None

    def set_group_sync_status(self, group_id: int, status: str,
                              member_count: int | None = None,
                              error: str | None = None) -> None:
        if member_count is None:
            self._exec(
                "UPDATE groups SET status=?, last_synced_at=?, last_error=? "
                "WHERE id=?",
                (status, time.time(), error, group_id),
            )
        else:
            self._exec(
                "UPDATE groups SET status=?, member_count=?, last_synced_at=?, "
                "last_error=? WHERE id=?",
                (status, member_count, time.time(), error, group_id),
            )

    def list_groups_for_account(self, account_id: int) -> list[dict]:
        rows = self._query("SELECT * FROM groups WHERE owner_account_id=? ORDER BY id",
                           (account_id,))
        return [dict(r) for r in rows]

    # -- projects -----------------------------------------------------------
    def add_project(self, group_id: int, project_slug: str,
                    gitlab_project_id: int | None = None,
                    status: str = "pending") -> int:
        self._exec(
            "INSERT INTO projects(group_id, gitlab_project_id, project_slug, status, "
            "created_at) VALUES(?,?,?,?,?) "
            "ON CONFLICT(group_id, project_slug) DO UPDATE SET "
            "gitlab_project_id=excluded.gitlab_project_id, status=excluded.status",
            (group_id, gitlab_project_id, project_slug, status, time.time()),
        )
        rows = self._query(
            "SELECT id FROM projects WHERE group_id=? AND project_slug=?",
            (group_id, project_slug))
        return rows[0]["id"]

    def list_projects(self) -> list[dict]:
        rows = self._query("SELECT * FROM projects ORDER BY id")
        return [dict(r) for r in rows]

    def list_projects_for_group(self, group_id: int) -> list[dict]:
        rows = self._query(
            "SELECT * FROM projects WHERE group_id=? ORDER BY id",
            (group_id,))
        return [dict(r) for r in rows]

    # -- members ------------------------------------------------------------
    def add_member(self, group_id: int, account_id: int,
                   status: str = "pending") -> int:
        self._exec(
            "INSERT INTO members(group_id, account_id, status, created_at) "
            "VALUES(?,?,?,?) "
            "ON CONFLICT(group_id, account_id) DO UPDATE SET status=excluded.status",
            (group_id, account_id, status, time.time()),
        )
        rows = self._query(
            "SELECT id FROM members WHERE group_id=? AND account_id=?",
            (group_id, account_id))
        return rows[0]["id"]

    def list_members(self, group_id: int) -> list[dict]:
        rows = self._query("SELECT * FROM members WHERE group_id=? ORDER BY id",
                           (group_id,))
        return [dict(r) for r in rows]

    # -- observed GitLab group members -------------------------------------
    def replace_group_members(self, group_id: int,
                              members: list[dict]) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM group_members WHERE group_id=?",
                               (group_id,))
            now = time.time()
            for member in members:
                gitlab_user_id = member.get("id")
                linked = self._conn.execute(
                    "SELECT id FROM accounts WHERE gitlab_user_id=?",
                    (gitlab_user_id,),
                ).fetchone()
                account_id = linked["id"] if linked else None
                self._conn.execute(
                    "INSERT INTO group_members(group_id, gitlab_user_id, "
                    "username, name, state, access_level, account_id, "
                    "last_seen_at) VALUES(?,?,?,?,?,?,?,?)",
                    (
                        group_id,
                        gitlab_user_id,
                        member.get("username"),
                        member.get("name"),
                        member.get("state"),
                        member.get("access_level"),
                        account_id,
                        now,
                    ),
                )
            self._conn.commit()

    def list_group_members(self, group_id: int | None = None) -> list[dict]:
        if group_id is None:
            rows = self._query(
                "SELECT gm.*, g.group_path, a.username AS linked_username "
                "FROM group_members gm "
                "JOIN groups g ON g.id = gm.group_id "
                "LEFT JOIN accounts a ON a.id = gm.account_id "
                "ORDER BY g.group_path, gm.username")
        else:
            rows = self._query(
                "SELECT gm.*, g.group_path, a.username AS linked_username "
                "FROM group_members gm "
                "JOIN groups g ON g.id = gm.group_id "
                "LEFT JOIN accounts a ON a.id = gm.account_id "
                "WHERE gm.group_id=? ORDER BY gm.username",
                (group_id,))
        return [dict(r) for r in rows]

    # -- contexts -----------------------------------------------------------
    def add_context(self, account_id: int, group_path: str,
                    project_slug: str) -> int:
        self._exec(
            "INSERT INTO contexts(account_id, group_path, project_slug, available, "
            "created_at) VALUES(?,?,?,1,?) "
            "ON CONFLICT(account_id, group_path, project_slug) DO NOTHING",
            (account_id, group_path, project_slug, time.time()),
        )
        rows = self._query(
            "SELECT id FROM contexts WHERE account_id=? AND group_path=? "
            "AND project_slug=?", (account_id, group_path, project_slug))
        return rows[0]["id"]

    def list_contexts(self) -> list[dict]:
        rows = self._query(
            "SELECT c.*, a.username, a.available AS account_available "
            "FROM contexts c JOIN accounts a ON a.id=c.account_id ORDER BY c.id")
        return [dict(r) for r in rows]

    def set_context_available(self, context_id: int, available: bool) -> None:
        self._exec("UPDATE contexts SET available=? WHERE id=?",
                   (1 if available else 0, context_id))

    def get_context(self, context_id: int) -> Optional[dict]:
        rows = self._query(
            "SELECT c.*, a.username, a.available AS account_available "
            "FROM contexts c JOIN accounts a ON a.id=c.account_id "
            "WHERE c.id=?",
            (context_id,),
        )
        return dict(rows[0]) if rows else None

    # -- Duo workflow sessions ---------------------------------------------
    def get_duo_session(self, session_key: str, context_id: int) -> Optional[str]:
        rows = self._query(
            "SELECT duo_session_id FROM duo_sessions "
            "WHERE session_key=? AND context_id=?",
            (session_key, context_id),
        )
        return rows[0]["duo_session_id"] if rows else None

    def set_duo_session(self, session_key: str, context_id: int,
                        duo_session_id: str) -> None:
        now = time.time()
        self._exec(
            "INSERT INTO duo_sessions(session_key, context_id, duo_session_id, "
            "created_at, updated_at) VALUES(?,?,?,?,?) "
            "ON CONFLICT(session_key, context_id) DO UPDATE SET "
            "duo_session_id=excluded.duo_session_id, updated_at=excluded.updated_at",
            (session_key, context_id, str(duo_session_id), now, now),
        )

    # -- logs ---------------------------------------------------------------
    def log(self, message: str, level: str = "info", category: str = "general") -> None:
        self._exec(
            "INSERT INTO logs(ts, level, category, message) VALUES(?,?,?,?)",
            (time.time(), level, category, message),
        )

    def list_logs(self, limit: int = 200) -> list[dict]:
        rows = self._query("SELECT * FROM logs ORDER BY id DESC LIMIT ?", (limit,))
        return [dict(r) for r in rows]
