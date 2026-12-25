"""A small OpenID Connect provider on its own port: a real HTTP service, with a page where a browser picks a person.

It checks what a real one checks (client secret, PKCE, one use per code), and ``spoil`` lets a test make it lie.
"""

from __future__ import annotations

import base64
import hashlib
import html
import json
import secrets
import threading
import time
from collections.abc import Callable
from typing import Any
from urllib.parse import urlencode

import jwt
import uvicorn
from cryptography.hazmat.primitives.asymmetric import rsa
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response
from starlette.routing import Route

CLIENT_ID, CLIENT_SECRET = "archie", "demo-client-secret"


def new_key() -> rsa.RSAPrivateKey:
    return rsa.generate_private_key(public_exponent=65537, key_size=2048)


class FakeIdp:
    def __init__(self, port: int, people: dict[str, dict[str, Any]]) -> None:
        self.issuer = f"http://127.0.0.1:{port}"
        self.people = people  # by subject: their claims
        self.key, self.key_id = new_key(), "k1"
        self.spoil: Callable[[dict[str, Any]], dict[str, Any]] = lambda claims: claims
        self.sign: Callable[[dict[str, Any]], str] = self._sign
        self.thin = False  # like Okta: the email address only from userinfo
        self._codes: dict[str, dict[str, str]] = {}
        self._access: dict[str, str] = {}
        app = Starlette(
            routes=[
                Route("/.well-known/openid-configuration", self._discovery),
                Route("/keys", self._keys),
                Route("/authorize", self._authorize),
                Route("/token", self._token, methods=["POST"]),
                Route("/userinfo", self._userinfo),
            ]
        )
        self._server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        self._thread = threading.Thread(target=self._server.run, daemon=True)

    def __enter__(self) -> FakeIdp:
        self._thread.start()
        deadline = time.monotonic() + 15
        while not self._server.started:
            assert time.monotonic() < deadline, "the stand-in sign-in service didn't start"
            time.sleep(0.02)
        return self

    def __exit__(self, *_: object) -> None:
        self._server.should_exit = True
        self._thread.join(10)

    async def _discovery(self, _: Request) -> Response:
        pages = {
            "authorization_endpoint": "authorize",
            "token_endpoint": "token",
            "jwks_uri": "keys",
            "userinfo_endpoint": "userinfo",
        }
        return JSONResponse({"issuer": self.issuer} | {name: f"{self.issuer}/{path}" for name, path in pages.items()})

    async def _keys(self, _: Request) -> Response:
        key = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key()))
        return JSONResponse({"keys": [key | {"kid": self.key_id, "use": "sig", "alg": "RS256"}]})

    async def _authorize(self, request: Request) -> Response:
        query = dict(request.query_params)
        assert query["response_type"] == "code" and query["code_challenge_method"] == "S256"
        if "as" not in query:
            links = "".join(
                f'<p><a href="/authorize?{html.escape(urlencode(query | {"as": subject}))}">'
                f"{html.escape(str(claims['name']))}</a></p>"
                for subject, claims in self.people.items()
            )
            return HTMLResponse(f"<title>Sign in</title><h1>Who are you?</h1>{links}")
        code = secrets.token_urlsafe(16)
        self._codes[code] = query
        answer = urlencode({"code": code, "state": query["state"]})
        return RedirectResponse(f"{query['redirect_uri']}?{answer}", status_code=303)

    async def _token(self, request: Request) -> Response:
        form = dict(await request.form())
        basic = base64.b64decode(request.headers.get("authorization", "").removeprefix("Basic ")).decode()
        asked = self._codes.pop(str(form["code"]), None)
        challenge = base64.urlsafe_b64encode(hashlib.sha256(str(form["code_verifier"]).encode()).digest())
        if (
            asked is None
            or basic != f"{CLIENT_ID}:{CLIENT_SECRET}"
            or challenge.rstrip(b"=").decode() != asked["code_challenge"]
            or form["redirect_uri"] != asked["redirect_uri"]
        ):
            return JSONResponse({"error": "invalid_grant"}, status_code=400)
        now, person = int(time.time()), self.people[asked["as"]]
        claims = {"iss": self.issuer, "aud": CLIENT_ID, "sub": asked["as"], "iat": now, "exp": now + 300}
        claims |= {"nonce": asked["nonce"]} | ({} if self.thin else person)
        access = secrets.token_urlsafe(16)
        self._access[access] = asked["as"]
        return JSONResponse({"id_token": self.sign(self.spoil(claims)), "access_token": access, "token_type": "Bearer"})

    def _sign(self, claims: dict[str, Any]) -> str:
        return jwt.encode(claims, self.key, algorithm="RS256", headers={"kid": self.key_id})

    async def _userinfo(self, request: Request) -> Response:
        subject = self._access[request.headers["authorization"].removeprefix("Bearer ")]
        return JSONResponse({"sub": subject} | self.people[subject])
