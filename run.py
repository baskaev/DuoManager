"""DuoManager launcher and small local CLI.

Usage:
    python run.py [--host 127.0.0.1] [--port 8787] [--no-browser]
    python run.py projectpath .
    python run.py claude .

Binds the local API/UI to 127.0.0.1 by default and opens the UI.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import urllib.error
import urllib.request
import webbrowser

from duomanager import config
from duomanager.api import serve
from duomanager.security import TokenVault, dpapi_available
from duomanager.service import Service
from duomanager.storage import Storage


def api_base(host: str, port: int) -> str:
    return f"http://{host}:{port}"


def post_json(url: str, payload: dict) -> dict:
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(detail)
            message = body.get("error") or body
        except json.JSONDecodeError:
            message = detail or exc.reason
        raise RuntimeError(f"DuoManager API error {exc.code}: {message}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(
            "DuoManager API is not available. Start it first with "
            "`python C:\\Users\\tamu\\Desktop\\DuoManager\\run.py --no-browser`."
        ) from exc


def set_projectpath(path: str, host: str, port: int) -> dict:
    resolved = os.path.abspath(path or ".")
    if not os.path.isdir(resolved):
        raise RuntimeError(f"Directory does not exist: {resolved}")
    return post_json(f"{api_base(host, port)}/api/workspace", {"path": resolved})


def run_projectpath(args) -> int:
    result = set_projectpath(args.path, args.host, args.port)
    print(f"DuoManager workspace: {result['workspace']}")
    return 0


def run_claude(args) -> int:
    result = set_projectpath(args.path, args.host, args.port)
    base_url = api_base(args.host, args.port)
    print(f"DuoManager workspace: {result['workspace']}")
    print(f"ANTHROPIC_BASE_URL: {base_url}")
    env = os.environ.copy()
    env["ANTHROPIC_BASE_URL"] = base_url
    env["ANTHROPIC_API_KEY"] = args.api_key
    env.pop("ANTHROPIC_AUTH_TOKEN", None)
    cmd = [
        "claude",
        "--model",
        args.model,
        "--permission-mode",
        args.permission_mode,
    ]
    if args.dangerously_skip_permissions:
        cmd.append("--dangerously-skip-permissions")
    cmd.extend(args.claude_args)
    return subprocess.call(cmd, env=env)


def run_server(args) -> int:
    storage = Storage(config.db_path(), vault=TokenVault())
    service = Service(storage)

    url = api_base(args.host, args.port)
    print(f"DuoManager UI:  {url}")
    print(f"Database:       {config.db_path()}")
    print(f"Token storage:  {'Windows DPAPI' if dpapi_available() else 'dev fallback (insecure)'}")
    if not args.no_browser:
        try:
            webbrowser.open(url)
        except Exception:
            pass
    serve(service, host=args.host, port=args.port, block=True)
    return 0


def main():
    parser = argparse.ArgumentParser(description="DuoManager local server")
    sub = parser.add_subparsers(dest="command")

    projectpath = sub.add_parser(
        "projectpath",
        help="Set DuoManager workspace to a path, e.g. `duomanager projectpath .`.",
    )
    projectpath.add_argument("path", nargs="?", default=".")
    projectpath.add_argument("--host", default=config.DEFAULT_HOST)
    projectpath.add_argument("--port", type=int, default=config.DEFAULT_PORT)
    projectpath.set_defaults(func=run_projectpath)

    claude = sub.add_parser(
        "claude",
        help="Set workspace, configure Anthropic env vars, then launch Claude Code.",
    )
    claude.add_argument("path", nargs="?", default=".")
    claude.add_argument("--host", default=config.DEFAULT_HOST)
    claude.add_argument("--port", type=int, default=config.DEFAULT_PORT)
    claude.add_argument("--model", default="claude-opus-4.8")
    claude.add_argument("--api-key", default="any")
    claude.add_argument("--permission-mode", default="bypassPermissions")
    claude.add_argument(
        "--no-dangerously-skip-permissions",
        dest="dangerously_skip_permissions",
        action="store_false",
    )
    claude.add_argument("claude_args", nargs=argparse.REMAINDER)
    claude.set_defaults(func=run_claude, dangerously_skip_permissions=True)

    parser.add_argument("--host", default=config.DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=config.DEFAULT_PORT)
    parser.add_argument("--no-browser", action="store_true")
    args = parser.parse_args()
    try:
        if hasattr(args, "func"):
            return args.func(args)
        return run_server(args)
    except RuntimeError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
