"""Token masking and secure local token storage.

Security design:
- Tokens are NEVER printed or returned in full anywhere in the UI/logs/API.
- ``mask_token`` produces a safe, redacted representation.
- ``TokenVault`` encrypts tokens at rest. On Windows it uses DPAPI
  (CryptProtectData) so only the current user can decrypt. A local
  XOR-based fallback is provided ONLY for development on non-Windows
  systems or when DPAPI is unavailable. The fallback is clearly marked
  as insecure.
"""

from __future__ import annotations

import base64
import hashlib
import os
import re
import sys

# ---------------------------------------------------------------------------
# Masking
# ---------------------------------------------------------------------------

MASK = "********"


def mask_token(token: str | None) -> str:
    """Return a masked representation of a token, safe for UI and logs.

    Shows at most the first 3 and last 2 characters for very long tokens,
    otherwise fully masked. Never reveals enough to reconstruct the token.
    """
    if not token:
        return ""
    token = str(token)
    if len(token) <= 8:
        return MASK
    return f"{token[:3]}{MASK}{token[-2:]}"


def mask_command(command) -> str:
    """Mask any GitLab token inside a command/list/string for logging."""
    if isinstance(command, (list, tuple)):
        masked = []
        skip_next = False
        for i, part in enumerate(command):
            if skip_next:
                masked.append(mask_token(part))
                skip_next = False
                continue
            part_text = str(part)
            masked.append(_mask_token_literals(part_text))
            if part_text.lower() in (
                "-gitlabtoken",
                "--gitlab-auth-token",
                "--token",
                "-token",
            ):
                skip_next = True
        return " ".join(_quote(p) for p in masked)
    # string form
    text = str(command)
    return _mask_token_in_string(text)


def _quote(part: str) -> str:
    part = str(part)
    if " " in part or "\\" in part:
        return f'"{part}"'
    return part


def _mask_token_in_string(text: str) -> str:
    # -GitLabToken "value", -GitLabToken value,
    # --gitlab-auth-token "value", --token "value", or unquoted forms.
    pattern = re.compile(
        r'((?:-GitLabToken|--gitlab-auth-token|--token|-token)\s+)(")?(\S+?)(\2|\b)',
        re.IGNORECASE,
    )
    masked = pattern.sub(
        lambda m: (
            f'{m.group(1)}{m.group(2) or ""}'
            f'{mask_token(m.group(3))}{m.group(2) or ""}'
        ),
        text,
    )
    return _mask_token_literals(masked)


def _mask_token_literals(text: str) -> str:
    pattern = re.compile(r'\bglpat-[A-Za-z0-9_\-\.]{8,}\b')
    return pattern.sub(lambda m: mask_token(m.group(0)), text)


# ---------------------------------------------------------------------------
# Encryption at rest
# ---------------------------------------------------------------------------

_PREFIX_DPAPI = "dpapi:"
_PREFIX_DEV = "dev:"


def dpapi_available() -> bool:
    return sys.platform == "win32"


def _dpapi_protect(data: bytes) -> bytes:
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD),
                    ("pbData", ctypes.POINTER(ctypes.c_char))]

    def to_blob(b: bytes) -> DATA_BLOB:
        buf = ctypes.create_string_buffer(b, len(b))
        return DATA_BLOB(len(b), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))

    blob_in = to_blob(data)
    blob_out = DATA_BLOB()
    if not ctypes.windll.crypt32.CryptProtectData(
        ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)
    ):
        raise OSError("CryptProtectData failed")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


def _dpapi_unprotect(data: bytes) -> bytes:
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD),
                    ("pbData", ctypes.POINTER(ctypes.c_char))]

    def to_blob(b: bytes) -> DATA_BLOB:
        buf = ctypes.create_string_buffer(b, len(b))
        return DATA_BLOB(len(b), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))

    blob_in = to_blob(data)
    blob_out = DATA_BLOB()
    if not ctypes.windll.crypt32.CryptUnprotectData(
        ctypes.byref(blob_in), None, None, None, None, 0, ctypes.byref(blob_out)
    ):
        raise OSError("CryptUnprotectData failed")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        ctypes.windll.kernel32.LocalFree(blob_out.pbData)


def _dev_key() -> bytes:
    """Derive a per-user/per-machine key for the dev fallback.

    NOT cryptographically strong; for development convenience only.
    """
    seed = f"{os.path.expanduser('~')}|duomanager-dev-key".encode("utf-8")
    return hashlib.sha256(seed).digest()


def _xor(data: bytes, key: bytes) -> bytes:
    return bytes(b ^ key[i % len(key)] for i, b in enumerate(data))


class TokenVault:
    """Encrypts/decrypts tokens for storage. Use DPAPI when available."""

    def __init__(self, allow_dev_fallback: bool = True):
        self.allow_dev_fallback = allow_dev_fallback

    def encrypt(self, token: str) -> str:
        raw = token.encode("utf-8")
        if dpapi_available():
            try:
                enc = _dpapi_protect(raw)
                return _PREFIX_DPAPI + base64.b64encode(enc).decode("ascii")
            except OSError:
                pass
        if not self.allow_dev_fallback:
            raise RuntimeError("DPAPI unavailable and dev fallback disabled")
        enc = _xor(raw, _dev_key())
        return _PREFIX_DEV + base64.b64encode(enc).decode("ascii")

    def decrypt(self, stored: str) -> str:
        if stored.startswith(_PREFIX_DPAPI):
            enc = base64.b64decode(stored[len(_PREFIX_DPAPI):])
            return _dpapi_unprotect(enc).decode("utf-8")
        if stored.startswith(_PREFIX_DEV):
            enc = base64.b64decode(stored[len(_PREFIX_DEV):])
            return _xor(enc, _dev_key()).decode("utf-8")
        # Legacy/plain (should not happen) - treat as plaintext
        return stored

    def is_dev_storage(self, stored: str) -> bool:
        return stored.startswith(_PREFIX_DEV)
