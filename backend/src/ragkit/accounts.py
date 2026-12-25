"""Accounts: the people who sign in, their roles, and what each role may do.

Passwords are hashed with scrypt from the standard library. Sessions and invite links are random tokens and only
their SHA-256 is stored, so a copy of the database cannot be used to sign in.

Roles, least to most: a **viewer** asks chatbots questions; an **editor** also creates, configures, builds and
shares them and reads activity; an **owner** also manages people, reads the audit log and deletes chatbots.
"""

from __future__ import annotations

import hashlib
import hmac
import re
import secrets
from dataclasses import dataclass

from ragkit.access import STRANGER, Reader

ROLES = ("viewer", "editor", "owner")
SESSION_DAYS = 14
INVITE_DAYS = 7
MIN_PASSWORD = 10
_SCRYPT = {"n": 2**14, "r": 8, "p": 1}

# Everything a viewer may call; anything not listed needs an editor (or an owner, below).
_VIEWER = re.compile(
    r"GET /api/kbs(/[^/]+(/suggestions)?)?"
    r"|POST /api/kbs/[^/]+/(chat|feedback)"
    r"|GET /api/kbs/[^/]+/passages/[^/]+/page"
    r"|DELETE /api/kbs/[^/]+/sessions/[^/]+"
    r"|GET /api/system/(health|ready|capabilities)"
    r"|GET /v1/models|POST /v1/chat/completions|[A-Z]+ /mcp"
)
# Provider keys are owner business: only owners add or remove model connections.
_OWNER = re.compile(
    r"[A-Z]+ /api/(users|audit|keys|sign-in-services)(/.*)?|DELETE /api/kbs/[^/]+(/questions)?"
    r"|[A-Z]+ /api/kbs/[^/]+/access"
    r"|(POST|DELETE) /api/(connections|source-accounts)(/.*)?"
    r"|PUT /api/prices"
)


@dataclass(frozen=True)
class Identity:
    """Who is making a request: a signed-in person, an API key, or anyone on an open local install."""

    name: str
    role: str
    user_id: str | None = None
    kb_id: str | None = None  # a key limited to one chatbot


KEY_SCOPES = {"ask": "viewer", "manage": "editor"}  # a key's scope is its role; no key is ever an owner
KEY_PREFIX = "rk_"
# Besides its own chatbot's routes, a key for one chatbot may read only what describes the system itself.
_KEY_GLOBAL = re.compile(
    r"GET /api/(schema|presets/[^/]+|system/(health|ready|capabilities))"
    r"|GET /v1/models|POST /v1/chat/completions|[A-Z]+ /mcp"  # these keep to the key's chatbot themselves
)


def key_allows(method: str, path: str, kb_id: str) -> bool:
    """Whether a key limited to ``kb_id`` may call this route (its role is checked separately)."""
    path = path.rstrip("/")
    return (
        path == f"/api/kbs/{kb_id}"
        or path.startswith(f"/api/kbs/{kb_id}/")
        or bool(_KEY_GLOBAL.fullmatch(f"{method} {path}"))
    )


def reader_of(identity: Identity | None) -> Reader:
    """Whoever manages documents sees them all; everyone else sees what the access rules leave them."""
    if identity is None:
        return STRANGER
    return Reader(identity.user_id, sees_all=rank(identity.role) >= rank("editor"))


def rank(role: str) -> int:
    return ROLES.index(role)


def required_role(method: str, path: str) -> str:
    request = f"{method} {path.rstrip('/')}"
    if _OWNER.fullmatch(request):
        return "owner"
    return "viewer" if _VIEWER.fullmatch(request) else "editor"


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, **_SCRYPT)
    return f"scrypt${salt.hex()}${digest.hex()}"


def check_password(password: str, stored: str | None) -> bool:
    scheme, _, rest = (stored or "").partition("$")
    salt, _, digest = rest.partition("$")
    if scheme != "scrypt" or not salt or not digest:
        return False
    candidate = hashlib.scrypt(password.encode(), salt=bytes.fromhex(salt), **_SCRYPT)
    return hmac.compare_digest(candidate.hex(), digest)


def password_problem(password: str) -> str | None:
    if len(password) < MIN_PASSWORD:
        return f"Use at least {MIN_PASSWORD} characters."
    return None


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def new_token() -> tuple[str, str]:
    """A random token for a cookie or link, and the hash that is stored."""
    token = secrets.token_urlsafe(32)
    return token, token_hash(token)
