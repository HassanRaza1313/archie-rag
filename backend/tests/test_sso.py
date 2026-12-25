"""Single sign-on against a real OpenID Connect service on another port, honest and dishonest."""

from __future__ import annotations

import socket
import time
from collections.abc import Callable, Iterator
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ragkit.api import create_app
from ragkit.settings import Settings
from ragkit.sso import issuer_for, read_claims
from tests.conftest import FakeRegistry
from tests.fake_idp import CLIENT_ID, CLIENT_SECRET, FakeIdp, new_key

APP = "http://testserver"
OTHER_KEY = new_key()


@pytest.fixture
def idp() -> Iterator[FakeIdp]:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    people = {
        "u-ada": {"name": "Ada", "email": "Ada@Example.com", "email_verified": True},
        "u-ben": {"name": "Ben", "email": "ben@partner.org", "email_verified": True},
        "u-eve": {"name": "Eve", "email": "ada@example.com", "email_verified": False},
        "u-new": {"name": "New Ada", "email": "ada@example.com", "email_verified": True},
    }
    with FakeIdp(port, people) as service:
        yield service


@pytest.fixture
def app(settings: Settings, registry: FakeRegistry) -> Iterator[FastAPI]:
    application = create_app(settings, providers=registry)  # type: ignore[arg-type]
    with TestClient(application):
        yield application


@pytest.fixture
def owner(app: FastAPI) -> TestClient:
    client = TestClient(app)
    made = client.post("/api/auth/owner", json={"email": "own@example.com", "name": "O", "password": "long enough pw"})
    assert made.status_code == 201
    return client


def connect(owner: TestClient, idp: FakeIdp, **changes: Any) -> dict[str, Any]:
    body = {
        "kind": "other",
        "address": idp.issuer,
        "client_id": CLIENT_ID,
        "client_secret": CLIENT_SECRET,
        "app_url": APP,
    }
    response = owner.post("/api/sign-in-services", json=body | changes)
    assert response.status_code == 201, response.text
    assert CLIENT_SECRET not in response.text + owner.get("/api/sign-in-services").text
    return response.json()


def at_the_service(app: FastAPI, person: str) -> tuple[TestClient, str]:
    """A new browser that chose ``person`` at the service, and the address it is sent back to."""
    browser = TestClient(app, follow_redirects=False)
    service = browser.get("/api/auth/sso").json()[0]["id"]
    sent = browser.get(f"/api/auth/sso/{service}")
    assert sent.status_code == 303
    back = httpx.get(sent.headers["location"] + f"&as={person}").headers["location"]
    assert back.startswith(f"{APP}/api/auth/sso/callback?")
    return browser, back.removeprefix(APP)


def sign_in(app: FastAPI, person: str) -> tuple[TestClient, str]:
    """Where a person ends up: "/" when signed in, otherwise the reason they were refused."""
    browser, back = at_the_service(app, person)
    ended = browser.get(back)
    assert ended.status_code == 303
    location = ended.headers["location"]
    signed_in = browser.get("/api/auth/me").json()["user"] is not None
    assert signed_in == (location == "/")
    return browser, location.removeprefix("/?sign-in=")


def test_an_invited_person_signs_in_and_stays_the_same_person(app: FastAPI, owner: TestClient, idp: FakeIdp) -> None:
    connect(owner, idp)
    assert sign_in(app, "u-ada")[1] == "uninvited"
    invited = owner.post("/api/users", json={"email": "ada@example.com", "role": "editor"}).json()

    ada, ended = sign_in(app, "u-ada")
    assert ended == "/"
    me = ada.get("/api/auth/me").json()
    assert me["role"] == "editor" and me["user"]["name"] == "Ada" and me["user"]["has_password"] is False
    assert ada.get("/api/kbs").status_code == 200 and ada.get("/api/users").status_code == 403
    person = next(p for p in owner.get("/api/users").json() if p["email"] == "ada@example.com")
    assert person["joined"]
    assert owner.get(f"/api/auth/invite/{invited['invite_token']}").status_code == 404  # the invitation is used up

    idp.people["u-ada"]["email"] = "ada.lovelace@example.com"  # a new address, still the same person
    again, _ = sign_in(app, "u-ada")
    assert again.get("/api/auth/me").json()["user"]["id"] == me["user"]["id"]
    assert sign_in(app, "u-new")[1] == "mismatch"  # whoever gets her old address does not get her account

    owner.patch(f"/api/users/{me['user']['id']}", json={"disabled": True})
    assert ada.get("/api/kbs").status_code == 401 and sign_in(app, "u-ada")[1] == "disabled"
    log = [entry["action"] for entry in owner.get("/api/audit").json()]
    assert "signed in with your organisation" in log and "single sign-on refused: mismatch" in log


def test_listed_domains_join_as_viewers_and_unproven_addresses_never_count(
    app: FastAPI, owner: TestClient, idp: FakeIdp
) -> None:
    connect(owner, idp, domains=["example.com"])
    assert sign_in(app, "u-eve")[1] == "unverified"
    assert sign_in(app, "u-ben")[1] == "uninvited"
    ada, ended = sign_in(app, "u-ada")
    assert ended == "/" and ada.get("/api/auth/me").json()["role"] == "viewer"


def test_an_email_that_only_userinfo_gives(app: FastAPI, owner: TestClient, idp: FakeIdp) -> None:
    connect(owner, idp, domains=["example.com"])
    idp.thin = True
    assert sign_in(app, "u-ada")[1] == "/"


@pytest.mark.parametrize(
    "lie",
    [
        lambda idp: {"spoil": lambda c: c | {"nonce": "another sign-in's"}},
        lambda idp: {"spoil": lambda c: c | {"aud": "another-app"}},
        lambda idp: {"spoil": lambda c: c | {"iss": "https://elsewhere.example"}},
        lambda idp: {"spoil": lambda c: c | {"exp": int(time.time()) - 3600}},
        lambda idp: {"spoil": lambda c: {k: v for k, v in c.items() if k != "exp"}},
        lambda idp: {"spoil": lambda c: c | {"aud": [CLIENT_ID, "x"], "azp": "x"}},
        lambda idp: {"sign": lambda c: jwt.encode(c, None, algorithm="none", headers={"kid": "k1"})},
        lambda idp: {"sign": lambda c: jwt.encode(c, "k" * 32, algorithm="HS256", headers={"kid": "k1"})},
        lambda idp: {"sign": lambda c: jwt.encode(c, OTHER_KEY, algorithm="RS256", headers={"kid": "k1"})},
        lambda idp: {"sign": lambda c: "not a token"},
    ],
    ids=["nonce", "audience", "issuer", "expired", "no-expiry", "azp", "unsigned", "hmac", "other-key", "garbage"],
)
def test_forged_tokens_are_refused(
    app: FastAPI, owner: TestClient, idp: FakeIdp, lie: Callable[[FakeIdp], dict[str, Any]]
) -> None:
    connect(owner, idp, domains=["example.com"])
    for name, value in lie(idp).items():
        setattr(idp, name, value)
    assert sign_in(app, "u-ada")[1] == "refused"
    assert len(owner.get("/api/users").json()) == 1


def test_a_sign_in_belongs_to_the_browser_that_started_it(app: FastAPI, owner: TestClient, idp: FakeIdp) -> None:
    connect(owner, idp, domains=["example.com"])
    attacker, link = at_the_service(app, "u-ada")
    victim = TestClient(app, follow_redirects=False)
    assert victim.get(link).headers["location"] == "/?sign-in=expired"  # not signed in to someone else's account
    state = parse_qs(urlsplit(link).query)["state"][0]
    assert attacker.get(link.replace(state, "x" * 43)).headers["location"] == "/?sign-in=expired"

    browser, back = at_the_service(app, "u-ada")
    assert browser.get(back).headers["location"] == "/"
    assert browser.get(back).headers["location"] == "/?sign-in=expired"  # each answer counts once
    refused, _ = at_the_service(app, "u-ada")
    service = refused.get("/api/auth/sso").json()[0]["id"]
    asked = refused.get(f"/api/auth/sso/{service}").headers["location"]
    state = parse_qs(urlsplit(asked).query)["state"][0]
    ended = refused.get("/api/auth/sso/callback", params={"error": "access_denied", "state": state})
    assert ended.headers["location"] == "/?sign-in=cancelled"


def test_replaced_signing_keys_are_picked_up(app: FastAPI, owner: TestClient, idp: FakeIdp) -> None:
    connect(owner, idp, domains=["example.com"])
    assert sign_in(app, "u-ada")[1] == "/"
    idp.key, idp.key_id = new_key(), "k2"
    assert sign_in(app, "u-ada")[1] == "/"


def test_setting_up_a_service(app: FastAPI, settings: Settings, idp: FakeIdp) -> None:
    body = {"kind": "other", "address": idp.issuer, "client_id": "a", "client_secret": "b", "app_url": APP}
    local = TestClient(app, client=("127.0.0.1", 1))
    early = local.post("/api/sign-in-services", json=body)
    assert early.status_code == 409 and "owner account first" in early.json()["detail"]
    local.post("/api/auth/owner", json={"email": "o@x.io", "name": "O", "password": "long enough pw"})
    assert local.post("/api/sign-in-services", json=body | {"address": f"{idp.issuer}/nothing"}).status_code == 422
    assert local.post("/api/sign-in-services", json=body | {"address": "http://example.com"}).status_code == 422
    assert local.post("/api/sign-in-services", json=body | {"app_url": "javascript:alert(1)"}).status_code == 422
    added = local.post("/api/sign-in-services", json=body)
    assert added.status_code == 201
    assert local.post("/api/sign-in-services", json=body).status_code == 409
    assert TestClient(app).get("/api/sign-in-services").status_code == 401
    assert local.delete(f"/api/sign-in-services/{added.json()['id']}").status_code == 204
    assert TestClient(app).get("/api/auth/sso").json() == []


def test_what_each_service_vouches_for() -> None:
    def email(kind: str, **claims: Any) -> str | None:
        return read_claims(kind, {"sub": "1", **claims}).email

    assert email("okta", email="a@x.io", email_verified=True) == "a@x.io"
    assert email("okta", email="a@x.io") is None
    # Google vouches for Gmail and the organisations it hosts, not for any address someone registered with.
    assert email("google", email="a@gmail.com", email_verified=True) == "a@gmail.com"
    assert email("google", email="a@x.io", email_verified=True, hd="x.io") == "a@x.io"
    assert email("google", email="a@x.io", email_verified=True) is None
    # Microsoft's email claim can be set to anyone's address; the sign-in name can't.
    assert email("microsoft", email="boss@x.io", preferred_username="a@x.io") == "a@x.io"
    assert email("microsoft", email="boss@x.io") is None
    assert email("microsoft", preferred_username="a_y.com#EXT#@x.onmicrosoft.com") is None

    guest = {"iss": "https://login.microsoftonline.com/ours/v2.0", "idp": "https://sts.windows.net/theirs/"}
    assert email("microsoft", preferred_username="boss@x.io", **guest) is None

    tenant = "1a2b3c4d-0000-1111-2222-333344445555"
    assert issuer_for("microsoft", tenant.upper()) == f"https://login.microsoftonline.com/{tenant}/v2.0"
    assert issuer_for("okta", "acme.okta.com/") == "https://acme.okta.com"
    for shared in ("common", "organizations", ""):
        with pytest.raises(ValueError, match="tenant"):
            issuer_for("microsoft", shared)
