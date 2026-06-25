"""GitLab OAuth (Authorization Code) helper, stdlib only.

OAuth credentials (application id and secret) are supplied by the user at
runtime and stored in settings; no real secrets live in source. The redirect
URI points back to the local API's /oauth/callback endpoint.

Scope is 'api' so the resulting token can manage groups/projects/members.
"""

from __future__ import annotations

import json
import secrets
import urllib.parse
import urllib.request


def build_authorize_url(base_url: str, client_id: str, redirect_uri: str,
                        scope: str = "api", state: str | None = None) -> tuple[str, str]:
    state = state or secrets.token_urlsafe(16)
    params = {
        "client_id": client_id,
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": scope,
        "state": state,
    }
    url = f"{base_url.rstrip('/')}/oauth/authorize?{urllib.parse.urlencode(params)}"
    return url, state


def exchange_code(base_url: str, client_id: str, client_secret: str,
                  code: str, redirect_uri: str, timeout: int = 20) -> dict:
    data = urllib.parse.urlencode({
        "client_id": client_id,
        "client_secret": client_secret,
        "code": code,
        "grant_type": "authorization_code",
        "redirect_uri": redirect_uri,
    }).encode("utf-8")
    req = urllib.request.Request(f"{base_url.rstrip('/')}/oauth/token", data=data,
                                 method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


def refresh_token(base_url: str, client_id: str, client_secret: str,
                  refresh_token: str, timeout: int = 20) -> dict:
    """Exchange a refresh token for a new access token.

    Uses the GitLab OAuth token endpoint with grant_type=refresh_token. The
    response typically includes a new access_token, refresh_token, expires_in
    and created_at. Tokens are never logged here.
    """
    data = urllib.parse.urlencode({
        "client_id": client_id,
        "client_secret": client_secret,
        "refresh_token": refresh_token,
        "grant_type": "refresh_token",
    }).encode("utf-8")
    req = urllib.request.Request(f"{base_url.rstrip('/')}/oauth/token", data=data,
                                 method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))
