"""Single sign-on with OpenID Connect: Google, Microsoft Entra ID, Okta and any other provider that speaks it.

The authorization-code flow with PKCE. What must match on the way back (state, nonce, PKCE verifier) travels in an
encrypted cookie of the browser that started, so any API process can finish and nobody else's browser can.

A person is recognised by the service's own permanent id for them. Their email address is used once, to find the
account an owner made for them, and only when the service vouches for it.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import re
import secrets
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx
import jwt

from ragkit.connections import decrypt, encrypt
from ragkit.settings import Settings
from ragkit.storage import Database

FLOW_SECONDS = 600
# Public-key signatures only: "none" and shared-secret ones could be forged.
ALGORITHMS = ["RS256", "RS384", "RS512", "PS256", "ES256", "ES384"]
CACHE_SECONDS = 3600
_TENANT = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")

LABELS = {"google": "Google", "microsoft": "Microsoft", "okta": "Okta", "other": "your organisation"}


class SsoError(Exception):
    """Sign-in refused. ``code`` picks the sentence the sign-in page shows."""

    def __init__(self, code: str, detail: str = "") -> None:
        super().__init__(detail or code)
        self.code = code


@dataclass(frozen=True)
class Claims:
    subject: str
    email: str | None  # only when the service vouches for it
    domain: str | None  # the organisation the service vouches for
    name: str


def issuer_for(kind: str, address: str) -> str:
    """The provider's OpenID address from the one thing its owner knows. ValueError says what is wrong with it."""
    address = address.strip().rstrip("/")
    if kind == "google":
        return "https://accounts.google.com"
    if kind == "microsoft":
        # Only one organisation's directory: the shared ones let any Microsoft customer claim any email address.
        if not _TENANT.fullmatch(address.lower()):
            raise ValueError("Enter your Directory (tenant) ID, like 1a2b3c4d-....")
        return f"https://login.microsoftonline.com/{address.lower()}/v2.0"
    if "://" not in address:
        address = f"https://{address}"
    if not _safe(address):
        raise ValueError("Enter an address that starts with https://")
    return address


def _safe(url: str) -> bool:
    parts = urlsplit(url)
    local = parts.hostname in ("127.0.0.1", "localhost", "::1")
    return bool(parts.hostname) and (parts.scheme == "https" or (parts.scheme == "http" and local))


class SignInServices:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._documents: dict[str, tuple[float, dict[str, Any]]] = {}

    async def _document(self, url: str, fresh: bool = False) -> dict[str, Any]:
        cached = self._documents.get(url)
        if cached and not fresh and cached[0] > time.monotonic():
            return cached[1]
        try:
            async with httpx.AsyncClient(timeout=10) as client:  # redirects are not followed
                response = await client.get(url)
            response.raise_for_status()
            document = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise SsoError("unreachable", f"couldn't read {url}: {type(exc).__name__}") from exc
        if not isinstance(document, dict):
            raise SsoError("unreachable", f"{url} is not a sign-in service")
        self._documents[url] = (time.monotonic() + CACHE_SECONDS, document)
        return document

    async def discover(self, issuer: str) -> dict[str, Any]:
        found = await self._document(f"{issuer}/.well-known/openid-configuration")
        if str(found.get("issuer", "")).rstrip("/") != issuer:
            raise SsoError("unreachable", f"the service calls itself {found.get('issuer')}, not {issuer}")
        for name in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
            if not _safe(str(found.get(name, ""))):
                raise SsoError("unreachable", f"the service gives no usable {name}")
        return found

    async def start(self, service: dict[str, Any]) -> tuple[str, str]:
        """Where to send the browser, and the cookie it must bring back."""
        found = await self.discover(service["issuer"])
        state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
        query = {
            "response_type": "code",
            "client_id": service["client_id"],
            "redirect_uri": redirect_uri(service),
            "scope": "openid email profile",
            "state": state,
            "nonce": nonce,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
        }
        flow = {"service": service["id"], "state": state, "nonce": nonce, "verifier": verifier, "at": time.time()}
        separator = "&" if "?" in found["authorization_endpoint"] else "?"
        return f"{found['authorization_endpoint']}{separator}{urlencode(query)}", encrypt(
            self._settings, json.dumps(flow)
        )

    def flow(self, cookie: str | None, state: str) -> dict[str, Any]:
        """The sign-in this browser started, if this is its answer."""
        opened = decrypt(self._settings, cookie) if cookie else None
        if opened is None:
            raise SsoError("expired")
        flow: dict[str, Any] = json.loads(opened)
        if time.time() - flow["at"] > FLOW_SECONDS or not hmac.compare_digest(flow["state"], state):
            raise SsoError("expired")
        return flow

    async def finish(self, service: dict[str, Any], flow: dict[str, Any], code: str) -> Claims:
        found = await self.discover(service["issuer"])
        secret = decrypt(self._settings, service["secret"])
        if secret is None:
            raise SsoError("unreachable", "the client secret can't be read here (a restored backup?); add it again")
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": redirect_uri(service),
            "code_verifier": flow["verifier"],
            "client_id": service["client_id"],
        }
        methods = found.get("token_endpoint_auth_methods_supported") or ["client_secret_basic"]
        basic: httpx.Auth | None = None
        if "client_secret_post" in methods:
            form["client_secret"] = secret
        else:
            basic = httpx.BasicAuth(service["client_id"], secret)
        try:
            async with httpx.AsyncClient(timeout=10, auth=basic) as client:
                response = await client.post(found["token_endpoint"], data=form)
            tokens = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise SsoError("unreachable", f"no answer from the token address: {type(exc).__name__}") from exc
        if response.status_code != 200 or not isinstance(tokens, dict) or "id_token" not in tokens:
            reason = tokens.get("error") if isinstance(tokens, dict) else None
            raise SsoError("refused", f"the service refused the code: {reason or response.status_code}")
        claims = await self._verified(found, service, flow, str(tokens["id_token"]))
        if "email" not in claims and service["kind"] != "microsoft" and _safe(str(found.get("userinfo_endpoint", ""))):
            claims = await self._user_info(found, str(tokens.get("access_token", "")), claims)
        return read_claims(service["kind"], claims)

    async def _verified(
        self, found: dict[str, Any], service: dict[str, Any], flow: dict[str, Any], token: str
    ) -> dict[str, Any]:
        try:
            key_id = jwt.get_unverified_header(token).get("kid")
            key = _key(await self._document(found["jwks_uri"]), key_id)
            if key is None:  # services replace their keys now and then
                key = _key(await self._document(found["jwks_uri"], fresh=True), key_id)
            if key is None:
                raise SsoError("refused", "the token is signed with an unknown key")
            claims: dict[str, Any] = jwt.decode(
                token,
                key,
                algorithms=ALGORITHMS,
                audience=service["client_id"],
                issuer=found["issuer"],
                leeway=60,
                options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            )
        except jwt.PyJWTError as exc:
            raise SsoError("refused", f"the token is not valid: {exc}") from exc
        if not hmac.compare_digest(str(claims.get("nonce", "")), flow["nonce"]):
            raise SsoError("refused", "the token belongs to another sign-in")
        if claims.get("azp", service["client_id"]) != service["client_id"]:
            raise SsoError("refused", "the token was made for another app")
        return claims

    async def _user_info(self, found: dict[str, Any], access_token: str, claims: dict[str, Any]) -> dict[str, Any]:
        """Okta leaves the email address out of the token and gives it here."""
        try:
            headers = {"Authorization": f"Bearer {access_token}"}
            async with httpx.AsyncClient(timeout=10) as client:
                response = await client.get(found["userinfo_endpoint"], headers=headers)
            response.raise_for_status()
            more = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise SsoError("unreachable", f"couldn't read who signed in: {type(exc).__name__}") from exc
        if not isinstance(more, dict) or more.get("sub") != claims["sub"]:
            raise SsoError("refused", "the service described someone else")
        return {**more, **claims}


def redirect_uri(service: dict[str, Any]) -> str:
    return f"{service['app_url']}/api/auth/sso/callback"


def _key(document: dict[str, Any], key_id: str | None) -> jwt.PyJWK | None:
    keys = [key for key in jwt.PyJWKSet.from_dict(document).keys if key.public_key_use in (None, "sig")]
    if key_id is None:
        return keys[0] if len(keys) == 1 else None
    return next((key for key in keys if key.key_id == key_id), None)


def read_claims(kind: str, claims: dict[str, Any]) -> Claims:
    email = str(claims.get("email") or "").strip().lower()
    domain = email.rpartition("@")[2]
    if kind == "microsoft":
        # Its email claim is whatever someone typed; the sign-in name is checked against the organisation's domains.
        email = str(claims.get("preferred_username") or "").strip().lower()
        domain = email.rpartition("@")[2]
        # Guests come from elsewhere: their name is marked, or `idp` names the directory they belong to.
        guest = "#ext#" in email or claims.get("idp", claims.get("iss")) != claims.get("iss")
        vouched = "@" in email and not guest
    else:
        vouched = "@" in email and claims.get("email_verified") in (True, "true")
    if kind == "google":
        # Google answers for its own mail and for organisations it hosts, not for other addresses people signed up with.
        hosted = str(claims.get("hd") or "").lower()
        vouched = vouched and (domain == "gmail.com" or hosted == domain)
    name = str(claims.get("name") or "").strip()[:100]
    return Claims(str(claims["sub"]), email if vouched else None, domain if vouched else None, name)


def person_for(db: Database, service: dict[str, Any], claims: Claims) -> dict[str, Any]:
    """The account this person signs in to: theirs already, the one they were invited to, or a new one if allowed."""
    with db.transaction():  # two tabs finishing together must not make two accounts
        if known := db.user_by_identity(service["id"], claims.subject):
            if known["disabled"]:
                raise SsoError("disabled")
            return known
        if claims.email is None:
            raise SsoError("unverified")
        user = db.user_by_email(claims.email)
        if user is None:
            if claims.domain not in service["domains"]:
                raise SsoError("uninvited", claims.email)
            user = db.get_user(db.create_user(claims.email, "viewer", claims.name))
            assert user is not None
        elif user["disabled"]:
            raise SsoError("disabled")
        elif db.has_identity(service["id"], user["id"]):
            # The address now belongs to someone else at the service; they don't inherit the account.
            raise SsoError("mismatch", claims.email)
        db.add_identity(service["id"], claims.subject, user["id"])
        db.update_user(user["id"], name=user["name"] or claims.name, invite_hash=None, invite_expires=None)
        return user
