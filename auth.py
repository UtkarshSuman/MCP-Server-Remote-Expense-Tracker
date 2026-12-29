"""
Authentication & identity layer for Expense Tracker Remote MCP Server.

Default mode (production / ChatGPT, Claude, Gemini):
  Google OAuth 2.1 via FastMCP's `GoogleProvider` OAuth proxy.
  Handles PKCE (S256), RFC 9728 Protected Resource Metadata, DCR, and CIMD.
  Open multi-user by default: every authenticated Google user gets an isolated
  `user_id` workspace (`google:<sub>`). Optionally set `ALLOWED_USERS` to a
  comma-separated list of emails to restrict access.

Optional local dev mode:
  Set `EXPENSE_AUTH_MODE=apikey` and `EXPENSE_API_KEYS=alice:<sha256>,...` to
  test over HTTP with static bearer tokens (not supported by claude.ai / ChatGPT
  custom connectors, which require OAuth 2.1).
"""

from __future__ import annotations

import hashlib
import hmac
import logging
import os
import re
from typing import Optional

from fastmcp.exceptions import ToolError
from fastmcp.server.auth import AccessToken, TokenVerifier
from fastmcp.server.auth.providers.google import GoogleProvider
from fastmcp.server.dependencies import get_access_token, get_http_request

log = logging.getLogger("expense-tracker.auth")

USER_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,39}$")
SUB_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def _load_allowed_emails() -> set[str]:
    raw = os.environ.get("ALLOWED_USERS", "").strip()
    if not raw:
        return set()
    return {e.strip().lower() for e in raw.split(",") if e.strip()}


ALLOWED_EMAILS = _load_allowed_emails()


def _load_api_hashes() -> dict[str, str]:
    """EXPENSE_API_KEYS='alice:<sha256-hex>,bob:<sha256-hex>' -> {user: hash}."""
    out: dict[str, str] = {}
    for part in os.environ.get("EXPENSE_API_KEYS", "").split(","):
        part = part.strip()
        if not part:
            continue
        user, _, digest = part.partition(":")
        user, digest = user.strip().lower(), digest.strip().lower()
        if user == "local" or not USER_RE.match(user) or not re.fullmatch(r"[0-9a-f]{64}", digest):
            log.error("Ignoring invalid EXPENSE_API_KEYS entry for user %r", user)
            continue
        out[user] = digest
    return out


API_HASHES = _load_api_hashes()


class ApiKeyVerifier(TokenVerifier):
    """Optional bearer-token auth for local HTTP testing."""

    def __init__(self, api_hashes: dict[str, str]) -> None:
        super().__init__()
        self._api_hashes = api_hashes

    async def verify_token(self, token: str) -> AccessToken | None:
        digest = hashlib.sha256(token.encode()).hexdigest()
        matched = None
        for user, expected in self._api_hashes.items():  # uniform timing, no early exit
            if hmac.compare_digest(digest, expected):
                matched = user
        if matched is None:
            return None
        return AccessToken(
            token=token,
            client_id=matched,
            subject=matched,
            scopes=["expenses"],
            claims={"sub": matched, "auth_mode": "apikey"},
        )


def build_auth_provider(transport: str):
    """Return the configured FastMCP auth provider for HTTP mode, or None for stdio."""
    if transport == "stdio":
        return None

    mode = os.environ.get("EXPENSE_AUTH_MODE", "google").strip().lower()
    if mode == "apikey":
        if not API_HASHES:
            raise RuntimeError(
                "EXPENSE_AUTH_MODE=apikey requires EXPENSE_API_KEYS. "
                "Generate one with: python main.py --create-key <user>"
            )
        log.info("Auth mode: API key (%d user(s))", len(API_HASHES))
        return ApiKeyVerifier(API_HASHES)

    if mode != "google":
        raise RuntimeError(f"Unsupported EXPENSE_AUTH_MODE={mode!r}. Use 'google' or 'apikey'.")

    client_id = os.environ.get("GOOGLE_CLIENT_ID", "").strip()
    client_secret = os.environ.get("GOOGLE_CLIENT_SECRET", "").strip()
    base_url = os.environ.get("BASE_URL", "").strip().rstrip("/")
    jwt_signing_key = os.environ.get("JWT_SIGNING_KEY", "").strip() or None

    missing = [
        name
        for name, val in (
            ("GOOGLE_CLIENT_ID", client_id),
            ("GOOGLE_CLIENT_SECRET", client_secret),
            ("BASE_URL", base_url),
        )
        if not val
    ]
    if missing:
        raise RuntimeError(
            f"Missing required Google OAuth environment variable(s): {', '.join(missing)}. "
            "See README.md for setup instructions."
        )

    if not jwt_signing_key:
        log.warning(
            "JWT_SIGNING_KEY is not set. Render restarts will invalidate issued OAuth tokens; "
            "set a persistent random JWT_SIGNING_KEY in production."
        )

    require_consent_raw = os.environ.get("REQUIRE_CONSENT", "true").strip().lower()
    require_consent: bool | str
    if require_consent_raw in {"false", "0", "no"}:
        require_consent = False
    elif require_consent_raw == "remember":
        require_consent = "remember"
    else:
        require_consent = True

    log.info(
        "Auth mode: Google OAuth 2.1 (base_url=%s, access=%s)",
        base_url,
        f"allowlist({len(ALLOWED_EMAILS)})" if ALLOWED_EMAILS else "open multi-user",
    )
    return GoogleProvider(
        client_id=client_id,
        client_secret=client_secret,
        base_url=base_url,
        required_scopes=[
            "openid",
            "https://www.googleapis.com/auth/userinfo.email",
        ],
        jwt_signing_key=jwt_signing_key,
        require_authorization_consent=require_consent,
        enable_cimd=True,
    )


def current_user() -> str:
    """Return the authenticated tenant ID (`google:<sub>` or `apikey:<user>`),
    or `'local'` when running in stdio/in-process mode."""
    tok = get_access_token()
    if tok is not None:
        claims = tok.claims or {}
        if claims.get("auth_mode") == "apikey":
            user = (tok.client_id or "").lower()
            if not USER_RE.match(user) or user == "local":
                raise ToolError("Invalid identity.")
            return f"apikey:{user}"

        email = (claims.get("email") or "").strip().lower()
        if ALLOWED_EMAILS and email not in ALLOWED_EMAILS:
            raise ToolError("Your Google account is not authorized to use this server.")

        sub = str(claims.get("sub") or tok.subject or tok.client_id or "").strip()
        if not SUB_RE.match(sub):
            raise ToolError("Invalid authenticated user identifier.")
        return f"google:{sub}"

    try:
        get_http_request()
    except RuntimeError:
        return "local"
    raise ToolError("Authentication required.")


def current_user_info() -> dict[str, Optional[str]]:
    """Return safe profile metadata for the current user."""
    user_id = current_user()
    tok = get_access_token()
    claims = (tok.claims or {}) if tok is not None else {}
    return {
        "user_id": user_id,
        "email": claims.get("email"),
        "name": claims.get("name"),
    }
