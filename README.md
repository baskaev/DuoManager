# DuoManager

Local automation for **GitLab Duo contexts**. DuoManager lets a team add
GitLab user access tokens, manually register existing GitLab groups, monitor
group owners and members, then apply and **auto-switch** the active Duo context
for a chosen local workspace through the GitLab Duo REST/WebSocket API.

DuoManager selects the right `token + group path + project slug`, calls GitLab
directly, and exposes a local OpenAI/Anthropic-compatible API for Claude Code.

## Highlights

- **Stdlib-first**: runs on the Python standard library only. No paid services.
- **Local UI** on `http://127.0.0.1:8787` showing workspace, local API URL,
  active account/group/project, users, groups, group members, projects, logs.
- **Secure tokens**: never shown or logged in full. Encrypted at rest with
  **Windows DPAPI** (with a clearly-marked dev fallback on non-Windows).
- **Local API** bound to `127.0.0.1` only. Accepts missing or any `Bearer`
  token for client compatibility and **never returns GitLab tokens**.
- **Filesystem scope** can be `workspace`, `desktop`, or `all`. The `all`
  mode gives Direct Duo local tools read/write access by absolute path across
  the local filesystem.
- **OpenAI-compatible** `/v1/models` and `/v1/chat/completions` endpoints.
  `/v1/chat/completions` and Anthropic-compatible `/v1/messages` run Duo
  through the active context and return client-compatible JSON responses.
- **Duo API backend**: DuoManager talks to GitLab Duo through the
  REST/WebSocket workflow API only. It does not launch any external Duo
  program and does not wrap a terminal UI with stdin/stdout heuristics.

## Assistant response policy

DuoManager is a context and tool bridge, not a canned chatbot. It must not
parse user chat text and return hard-coded, template, keyword-based, or
prewritten assistant responses. User-visible assistant content for
`/v1/chat/completions` and `/v1/messages` must come from Duo / the selected
model, except narrow API compatibility responses. See `POLICY.md`.

## Requirements

- Python 3.9+ (developed/tested on 3.14).
- Windows for DPAPI token encryption (the app runs cross-platform; DPAPI is
  Windows-specific).

## Setup

```cmd
cd C:\Users\tamu\Desktop\DuoManager
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt   :: only needed to run pytest
```

The application itself uses the Python standard library for the UI/API.
`websocket-client` is used by the direct GitLab Duo API backend.

## Run

```cmd
python run.py
```

Then open `http://127.0.0.1:8787`. Options:

```cmd
python run.py --host 127.0.0.1 --port 8787 --no-browser
```

## CLI helper

The installer-style wrapper `duomanager.cmd` is placed in
`C:\Users\tamu\.local\bin`, which is already on PATH.

From any project folder:

```powershell
duomanager projectpath .
$env:ANTHROPIC_BASE_URL="http://127.0.0.1:8787"
$env:ANTHROPIC_API_KEY="any"
Remove-Item Env:ANTHROPIC_AUTH_TOKEN -ErrorAction SilentlyContinue
claude --model claude-opus-4.8 --permission-mode bypassPermissions --dangerously-skip-permissions
```

Shortcut that does the same setup and launches Claude Code:

```powershell
duomanager claude .
```

The Duo request backend is API-only. Choose the backend before starting the
DuoManager server:

```cmd
set DUOMANAGER_DUO_BACKEND=direct       :: GitLab Duo REST/WebSocket API only
set DUOMANAGER_DUO_BACKEND=auto         :: alias for the same API-only path
python run.py --no-browser
```

PowerShell examples:

```powershell
# API-only mode: Claude Code talks to local API; DuoManager talks to GitLab API.
cd C:\Users\tamu\Desktop\DuoManager
$env:DUOMANAGER_DUO_BACKEND="direct"
python run.py --no-browser
```

In another PowerShell window, from any project folder, point Claude Code at the
already-running local API:

```powershell
duomanager projectpath .
$env:ANTHROPIC_BASE_URL="http://127.0.0.1:8787"
$env:ANTHROPIC_API_KEY="any"
Remove-Item Env:ANTHROPIC_AUTH_TOKEN -ErrorAction SilentlyContinue
claude --model claude-opus-4.8 --permission-mode bypassPermissions --dangerously-skip-permissions
```

DuoManager must not fake an interactive terminal session by parsing terminal
output or waiting for "quiet" periods. All model requests are handled through
the structured GitLab Duo API/WebSocket protocol.

## Workflow

1. **Set the workspace**. Direct Duo local tools resolve relative paths from
   this directory.
2. **Add users** by pasting GitLab user access tokens with `api` or `read_api`
   scope. The UI automatically discovers owned groups, group members and group
   projects visible to that token.
3. **Review discovered groups** in the Groups and Group Members tables.
   DuoManager periodically rescans GitLab in the background, and you can run a
   manual rescan from the Discovery panel.
4. **Apply / switch** the active context. DuoManager selects the local
   `token + group + project` tuple used by direct GitLab API calls.

## Users and groups

Create a GitLab personal access token with the **`api`** scope, paste it into
*Add User Token*. The token is validated through `GET /user`,
encrypted, and stored. Only a masked form (e.g. `glp********OP`) is ever shown.

After a token is added, DuoManager runs discovery:

- `GET /groups?owned=true` lists groups owned by the token user.
- `GET /groups/:id/members/all` syncs direct, inherited and invited members
  visible to that user.
- `GET /groups/:id/projects` imports projects and creates local contexts.

You can run discovery again from the *Users* table or with *Rescan all now*.
The UI also triggers background discovery periodically; the default interval is
15 minutes and can be changed with `DUOMANAGER_DISCOVERY_INTERVAL_SECONDS`.

Manual group entry remains available only as a hidden API fallback at
`POST /api/groups`; the normal UI flow does not require typing group paths.

The *Users* table is separate from the *Groups* and *Group Members* tables:

- *Users* shows the added GitLab users, masked tokens and credit status.
- *Groups* shows group path, owner, member count, status and sync errors.
- *Group Members* shows the actual members read from GitLab for each group.

### Credit status

GitLab's public docs describe GitLab Credits and the dashboard, but do not
document a simple public REST endpoint that returns exact per-user remaining
Duo credits for arbitrary tokens. DuoManager therefore stores a conservative
status per user: `unknown`, `available`, `low`, `exhausted`, or `error`.

The UI lets you mark a user as available or exhausted after a failed run. This
status is used for visibility and future switching logic; exact numeric credits
are stored only when a caller provides them through the local API.

## Local API endpoints

Base URL: `http://127.0.0.1:8787`

| Method | Path                     | Purpose                              |
|--------|--------------------------|--------------------------------------|
| GET    | `/api/health`            | Liveness                             |
| GET    | `/api/status`            | Active context + workspace snapshot  |
| GET    | `/api/accounts`          | Accounts (tokens masked)             |
| GET    | `/api/groups`            | Groups with owner and member count   |
| GET    | `/api/members`           | Synced GitLab group members          |
| GET    | `/api/projects`          | Provisioned projects                 |
| GET    | `/api/contexts`          | Available context tuples             |
| GET    | `/api/logs`              | Logs / switch history                |
| GET/POST | `/api/workspace`       | Get / set the workspace directory    |
| POST   | `/api/accounts`          | Add account by token                 |
| POST   | `/api/accounts/discover` | Discover groups/projects/members     |
| POST   | `/api/accounts/credits`  | Update local credit status           |
| POST   | `/api/groups`            | Hidden fallback: add existing group  |
| POST   | `/api/groups/sync`       | Sync one or all group member lists   |
| POST   | `/api/oauth/config`      | Save OAuth + parent group settings   |
| POST   | `/api/provision`         | Provision groups/projects/members    |
| POST   | `/api/apply`             | Apply a specific context             |
| POST   | `/api/switch`            | Manual or automatic context switch   |
| GET    | `/v1/models`             | OpenAI-compat model list             |
| POST   | `/v1/chat/completions`   | Run Duo and return chat completion   |
| POST   | `/v1/messages`           | Anthropic Messages-compatible API    |

### Examples

```cmd
:: Health
curl http://127.0.0.1:8787/api/health

:: Set workspace
curl -X POST http://127.0.0.1:8787/api/workspace ^
  -H "Content-Type: application/json" ^
  -d "{\"path\":\"C:\\Users\\tamu\\Desktop\\AntiyoyMultiplayer\\native\"}"

:: Add account (token is validated, masked, then discovery runs)
curl -X POST http://127.0.0.1:8787/api/accounts ^
  -H "Content-Type: application/json" ^
  -d "{\"token\":\"<YOUR_TOKEN>\",\"discover\":true}"

:: Rescan all token-owned groups/projects/members
curl -X POST http://127.0.0.1:8787/api/accounts/discover ^
  -H "Content-Type: application/json" ^
  -d "{}"

:: Sync all group members
curl -X POST http://127.0.0.1:8787/api/groups/sync -d "{}"

:: Allow Direct Duo tools to read/write the full local filesystem
curl -X POST http://127.0.0.1:8787/api/filesystem ^
  -H "Content-Type: application/json" ^
  -d "{\"scope\":\"all\"}"

:: Automatic switch to next available context
curl -X POST http://127.0.0.1:8787/api/switch -d "{}"

:: Send a Claude 4.8 request through the local API
curl -X POST http://127.0.0.1:8787/v1/chat/completions ^
  -H "Content-Type: application/json" ^
  -H "Authorization: Bearer anything" ^
  -d "{\"model\":\"claude_opus_4_8\",\"messages\":[{\"role\":\"user\",\"content\":\"Say hi\"}]}"

:: Claude Code / Anthropic Messages-compatible request
curl -X POST http://127.0.0.1:8787/v1/messages ^
  -H "Content-Type: application/json" ^
  -H "Authorization: Bearer anything" ^
  -d "{\"model\":\"claude-opus-4.8\",\"max_tokens\":256,\"messages\":[{\"role\":\"user\",\"content\":\"Say hi\"}]}"
```

The `Authorization` header is optional. A missing header or **any** `Bearer`
value is accepted for client compatibility; the bearer value is ignored and is
**never** used as a GitLab token. DuoManager uses the internally selected
GitLab user token from the active context.

## Context switching logic

When the current context becomes unavailable, DuoManager:

1. tries **other users in the same group/project**;
2. otherwise moves to the **next group/project**;
3. if nothing is available, stops and shows a clear error in the UI/logs.

Each switch only changes the active API context stored in DuoManager.

## Security notes

- Tokens are **encrypted at rest** (DPAPI on Windows; an XOR-based dev
  fallback only when DPAPI is unavailable — not for production use).
- Tokens are **masked** everywhere: UI and logs.
- The API **never returns GitLab tokens** and binds to `127.0.0.1` only.
- `/v1/chat/completions` and `/v1/messages` use the internally selected
  GitLab user token from encrypted local storage. Tokens are masked in logs.
- If direct REST/WebSocket reports quota/credit exhaustion, DuoManager marks
  that context unavailable and switches to the next API context.

## Tests

```cmd
:: unittest (no third-party deps)
python -m unittest discover -s tests

:: or pytest
pip install -r requirements.txt
python -m pytest -q
```

Covered: token masking, context selection, SQLite persistence, direct Duo
workflow behavior, and API auth behavior.

## Data location

SQLite database and settings live in `%APPDATA%\DuoManager\` on Windows
(override with `DUOMANAGER_DATA_DIR`).
