"""HTTP API (FastAPI): knowledge bases, config versions, builds, chat (SSE), traces, evaluation, system.

Streams use Server-Sent Events over ``POST``/``GET`` responses so they work with ``fetch`` and auth headers.
"""

from __future__ import annotations

import asyncio
import csv
import hmac
import importlib.util
import io
import ipaddress
import json
import logging
import re
import secrets
import shutil
import statistics
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal
from urllib.parse import quote

from fastapi import Depends, FastAPI, File, HTTPException, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, ValidationError

from ragkit import __version__, connections, otel, scope, sso
from ragkit.access import STRANGER, Reader, folder_choices, hidden_from, inside
from ragkit.accounts import (
    INVITE_DAYS,
    KEY_PREFIX,
    KEY_SCOPES,
    ROLES,
    SESSION_DAYS,
    Identity,
    check_password,
    hash_password,
    key_allows,
    new_token,
    password_problem,
    rank,
    reader_of,
    required_role,
    token_hash,
)
from ragkit.agent import Agent, ChatRequest, suggest_questions
from ragkit.cache import AnswerCache
from ragkit.chunking import embed_text_for
from ragkit.config import (
    INDEX_STAGES,
    PRESET_DESCRIPTIONS,
    PRESETS,
    KnowledgeBaseConfig,
    config_json_schema,
    deep_merge,
    preset_config,
)
from ragkit.connectors import ACCOUNT_KINDS, CONNECTORS, Account, ConnectorError
from ragkit.enrichment import SUMMARY_ORDINAL, Enrichment, requested
from ragkit.evaluation import GoldenItem, draft, evaluate, rerun
from ragkit.formats import IMAGE_TYPES, MEDIA_TYPES
from ragkit.gateway import add_gateway
from ragkit.index import BUILTIN_FILTER_FIELDS, VectorIndex
from ragkit.jobs import BUILD_STAGES, Builder, is_terminal, run_worker
from ragkit.layout import layout_available
from ragkit.notes import NOTES
from ragkit.observability import (
    UNMATCHED_ROUTE,
    Metrics,
    SloTargets,
    correlation_id,
    evaluate_slos,
    traceparent,
)
from ragkit.pages import PageError, PageRenderer, can_show
from ragkit.parsing import LAYOUT_ONLY
from ragkit.providers import ProviderError, ProviderRegistry
from ragkit.settings import Settings
from ragkit.sources import (
    SourceError,
    check_connector,
    discover,
    file_hash,
    list_folders,
    original_file,
    resolve_root,
)
from ragkit.storage import Database, JobConflictError, open_database
from ragkit.telemetry import Trace, request_id_var
from ragkit.textutil import bm25_document_vector, estimate_tokens
from ragkit.web import WebError, probe_site

logger = logging.getLogger(__name__)
access_logger = logging.getLogger("ragkit.access")

NAME_PATTERN = r"^[\p{L}\p{N}][\p{L}\p{M}\p{N} _.-]{0,79}$"  # letters of any language
SESSION_COOKIE = "archie_session"
SSO_COOKIE = "archie_sso"
# Checked when an email is unknown, so a wrong email takes as long as a wrong password.
_DUMMY_HASH = hash_password("not-a-real-password")
# Asking questions is not an administrative change, so it stays out of the audit log.
_NOT_AUDITED = re.compile(
    r"POST /api/kbs/[^/]+/(chat|eval|configs/validate)|DELETE /api/kbs/[^/]+/sessions/[^/]+"
    r"|POST /v1/chat/completions|[A-Z]+ /mcp"
)
ENGLISH_EMBEDDING = ("nomic-embed-text", "bge-small-en", "bge-base-en", "bge-large-en", "all-minilm", "mxbai-embed")
LOCAL_EMBEDDING = ("fastembed", "BAAI/bge-small-en-v1.5")  # runs inside Archie: no model server needed


@dataclass
class AppContext:
    settings: Settings
    db: Database
    index: VectorIndex
    providers: ProviderRegistry
    agent: Agent
    builder: Builder
    metrics: Metrics
    pages: PageRenderer
    services: sso.SignInServices
    worker_task: asyncio.Task[None] | None = None
    worker_stop: asyncio.Event = field(default_factory=asyncio.Event)


# Request bodies


class CreateKnowledgeBase(BaseModel):
    name: str = Field(pattern=NAME_PATTERN)
    preset: str = "balanced"
    config: dict[str, Any] = Field(default_factory=dict)


class ConfigBody(BaseModel):
    config: dict[str, Any]


class ChatBody(BaseModel):
    query: str = Field(min_length=1, max_length=4000)
    session_id: str | None = Field(default=None, max_length=100)
    filters: dict[str, str | int | list[str]] = Field(default_factory=dict, max_length=10)
    profile: dict[str, Annotated[str, Field(max_length=300)]] = Field(default_factory=dict, max_length=5)


class TryBody(BaseModel):
    query: str = Field(min_length=1, max_length=4000)
    version: int | None = None  # default: the current settings
    provider: str | None = Field(default=None, max_length=100)  # with model: answer with this one instead
    model: str | None = Field(default=None, min_length=1, max_length=200)


class FeedbackBody(BaseModel):
    trace_id: str = Field(min_length=1, max_length=64)
    rating: Literal["up", "down"] | None  # None takes a rating back


class SignInBody(BaseModel):
    email: str = Field(min_length=3, max_length=200)
    password: str = Field(min_length=1, max_length=200)


class OwnerBody(SignInBody):
    name: str = Field(default="", max_length=80)


class SignInServiceBody(BaseModel):
    kind: Literal["google", "microsoft", "okta", "other"]
    address: str = Field(default="", max_length=300)  # the tenant ID or the service's address; Google needs none
    client_id: str = Field(min_length=1, max_length=300)
    client_secret: str = Field(min_length=1, max_length=1000)
    app_url: str = Field(pattern=r"^https?://[^/?#\s]+$", max_length=300)  # where people open Archie
    domains: list[Annotated[str, Field(pattern=r"^[a-z0-9-]+(\.[a-z0-9-]+)+$")]] = Field([], max_length=20)


class AccessRule(BaseModel):
    folder: str = Field(min_length=1, max_length=2000)
    people: list[str] = Field(max_length=1000)  # user ids; none means editors and owners only


class AccessBody(BaseModel):
    rules: list[AccessRule] = Field(max_length=200)


class JoinBody(BaseModel):
    name: str = Field(default="", max_length=80)
    password: str = Field(max_length=200)


class PasswordBody(BaseModel):
    current: str = Field(max_length=200)
    new: str = Field(max_length=200)


class InviteBody(BaseModel):
    email: str = Field(min_length=3, max_length=200, pattern=r"^[^@\s]+@[^@\s]+$")
    role: Literal["viewer", "editor", "owner"] = "viewer"


class UserChange(BaseModel):
    role: Literal["viewer", "editor", "owner"] | None = None
    disabled: bool | None = None


class PriceBody(BaseModel):
    """US dollars per million tokens; both empty removes the price."""

    provider: str = Field(min_length=1, max_length=64)
    model: str = Field(min_length=1, max_length=200)
    input: float | None = Field(default=None, ge=0, le=100_000)
    output: float | None = Field(default=None, ge=0, le=100_000)


class ConnectionBody(BaseModel):
    kind: Literal["anthropic", "openai", "gemini", "ollama", "compatible"]
    name: str = Field("", max_length=60)
    base_url: str = Field("", max_length=300)
    api_key: str = Field("", max_length=1000)


class KeyBody(BaseModel):
    name: str = Field(min_length=1, max_length=60)
    kb_id: str | None = Field(default=None, max_length=40)  # None: every chatbot
    scope: Literal["ask", "manage"] = "ask"


class SourceAccountBody(BaseModel):
    kind: str = Field(max_length=40)
    name: str = Field("", max_length=60)
    settings: dict[str, Annotated[str, Field(max_length=500)]] = Field(default_factory=dict, max_length=10)
    secret: dict[str, Annotated[str, Field(max_length=20000)]] = Field(default_factory=dict, max_length=5)


class ShareBody(BaseModel):
    enabled: bool
    reset: bool = False


class ChunkEditBody(BaseModel):
    uri: str = Field(min_length=1, max_length=2000)
    ordinal: int = Field(ge=0)
    text: str | None = Field(default=None, min_length=1, max_length=40_000)
    excluded: bool = False


class EvalBody(BaseModel):
    version: int | None = None
    items: list[GoldenItem] = Field(min_length=1, max_length=500)


class GoldenBody(BaseModel):
    items: list[GoldenItem] = Field(max_length=500)


class DraftBody(BaseModel):
    count: int = Field(10, ge=1, le=30)


def _context(request: Request) -> AppContext:
    context: AppContext = request.app.state.context
    return context


Ctx = Annotated[AppContext, Depends(_context)]


def create_app(
    settings: Settings, *, providers: ProviderRegistry | None = None, in_process_worker: bool = False
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        db = open_database(settings)
        index = VectorIndex(settings)
        registry = providers or ProviderRegistry(settings, db)
        metrics = Metrics(db, settings.qdrant_mode)
        exporter = otel.exporter()

        def observe(trace: Trace) -> None:
            metrics.observe_trace(trace)
            if exporter:
                exporter.export(trace)

        context = AppContext(
            settings=settings,
            db=db,
            index=index,
            providers=registry,
            metrics=metrics,
            pages=PageRenderer(settings.parse_memory_mb),
            services=sso.SignInServices(settings),
            agent=Agent(db, index, registry, AnswerCache(db), observer=observe),
            builder=Builder(db, index, registry, settings),
        )
        if in_process_worker:
            context.worker_task = asyncio.create_task(run_worker(context.builder, stop=context.worker_stop))
        app.state.context = context
        try:
            async with mcp.session_manager.run():
                yield
        finally:
            context.worker_stop.set()
            if context.worker_task:
                await context.worker_task
            context.pages.close()
            if exporter:
                await asyncio.to_thread(exporter.close)  # sends what is still queued
            await registry.close()
            index.close()
            db.close()

    app = FastAPI(title="ragkit", version=__version__, lifespan=lifespan)
    background: set[asyncio.Task[None]] = set()  # strong references, so pending re-runs are not garbage-collected
    app.add_middleware(CORSMiddleware, allow_origins=settings.cors_origins, allow_methods=["*"], allow_headers=["*"])

    def identify(context: AppContext, request: Request) -> Identity | None:
        supplied = request.headers.get("authorization", "").removeprefix("Bearer ").strip()
        if settings.api_key and supplied and hmac.compare_digest(supplied.encode(), settings.api_key.encode()):
            return Identity("API key", "owner")
        if supplied.startswith(KEY_PREFIX) and (key := context.db.api_key_by_hash(token_hash(supplied))):
            return Identity(f"key {key['name']}", KEY_SCOPES[key["scope"]], kb_id=key["kb_id"])
        cookie = request.cookies.get(SESSION_COOKIE)
        if cookie and (user := context.db.session_user(token_hash(cookie))):
            return Identity(user["email"], user["role"], user["id"])
        if supplied:
            return None  # a wrong or revoked key is refused, never let through as an open install's owner
        if not settings.api_key and context.db.user_count() == 0 and _is_local(request):
            return Identity("local", "owner")  # a fresh install, used from its own machine or network
        return None

    @app.middleware("http")
    async def authenticate(request: Request, call_next: Any) -> Any:
        path, method = request.url.path, request.method
        context: AppContext | None = getattr(request.app.state, "context", None)
        guarded = (
            (path.startswith(("/api/", "/v1/", "/mcp")) or path == "/metrics")
            and method != "OPTIONS"
            and path not in ("/api/system/health", "/api/system/ready")
            and not path.startswith(("/api/share/", "/api/auth/"))  # a share token or sign-in is the credential
        )
        identity = await asyncio.to_thread(identify, context, request) if context else None
        request.state.identity = identity
        if guarded:
            if identity is None:
                return JSONResponse({"detail": "sign in first"}, status_code=401)
            if rank(identity.role) < rank(required_role(method, path)):
                return JSONResponse({"detail": f"a {identity.role} can't do this"}, status_code=403)
            if identity.kb_id and not key_allows(method, path, identity.kb_id):
                return JSONResponse({"detail": "this key is limited to one chatbot"}, status_code=403)
        response = await call_next(request)
        if (
            guarded
            and context
            and identity
            and method not in ("GET", "HEAD")
            and not _NOT_AUDITED.fullmatch(f"{method} {path}")
        ):
            route = getattr(request.scope.get("route"), "path", path)
            params = request.scope.get("path_params", {})
            target = params.get("kb_id") or params.get("user_id") or params.get("job_id")
            await asyncio.to_thread(context.db.audit, identity.name, f"{method} {route}", target, response.status_code)
        return response

    # Outermost middleware (added last): correlation id, access log and HTTP metrics for every request, 401s included.
    @app.middleware("http")
    async def correlate(request: Request, call_next: Any) -> Any:
        request_id = correlation_id(request.headers)
        token = request_id_var.set(request_id)
        started = time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            response.headers["X-Request-ID"] = request_id
            if parent := traceparent(request_id):
                response.headers["traceparent"] = parent
            return response
        finally:
            seconds = time.perf_counter() - started
            route = getattr(request.scope.get("route"), "path", None) or UNMATCHED_ROUTE
            context = getattr(request.app.state, "context", None)
            if context is not None and route != "/metrics":
                context.metrics.observe_http(request.method, route, status, seconds)
            access_logger.info("%s %s %d %.1fms", request.method, route, status, seconds * 1000)
            request_id_var.reset(token)

    @app.exception_handler(ProviderError)
    async def provider_error(_: Request, exc: ProviderError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=502)

    @app.exception_handler(SourceError)
    async def source_error(_: Request, exc: SourceError) -> JSONResponse:
        return JSONResponse({"detail": str(exc)}, status_code=422)

    def kb_or_404(context: AppContext, kb_id: str) -> dict[str, Any]:
        kb = context.db.get_kb(kb_id)
        if kb is None:
            raise HTTPException(404, "knowledge base not found")
        return kb

    def describe(context: AppContext, kb: dict[str, Any]) -> dict[str, Any]:
        active = context.db.active_job(kb["id"])
        jobs = context.db.list_jobs(kb["id"], limit=1)
        if active:
            status = "building"
        elif kb["active_collection"]:
            status = "ready" if kb["built_index_hash"] == kb["active_index_hash"] else "stale"
        elif jobs and jobs[0]["status"] == "failed":
            status = "failed"
        else:
            status = "draft"
        return {
            "id": kb["id"],
            "name": kb["name"],
            "status": status,
            "created_at": kb["created_at"],
            "active_version": kb["active_version"],
            "built_version": kb["built_version"],
            "documents": kb["document_count"],
            "chunks": kb["chunk_count"],
            "active_job": active,
            "last_job": jobs[0] if jobs else None,
            "share_token": kb.get("share_token"),
        }

    def parse_config(raw: dict[str, Any]) -> KnowledgeBaseConfig:
        try:
            return KnowledgeBaseConfig.model_validate(raw)
        except ValidationError as exc:
            raise HTTPException(422, json.loads(exc.json(include_url=False))) from exc

    # System

    @app.get("/api/system/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "version": __version__}

    @app.get("/api/system/ready")
    async def ready(context: Ctx, response: Response) -> dict[str, Any]:
        """For load balancers and Kubernetes: 503 until questions can be searched. Answers without sign-in."""
        qdrant = await asyncio.to_thread(context.index.ping)
        ollama = await context.providers.get("ollama").ping()
        response.status_code = 200 if qdrant else 503
        return {"ready": qdrant, "qdrant": qdrant, "ollama": ollama}

    @app.get("/api/system/capabilities")
    async def capabilities(context: Ctx) -> dict[str, Any]:
        return {
            "qdrant": context.index.capabilities(),
            "rerank_provider": context.settings.rerank_provider,
            "auth": bool(context.settings.api_key) or context.db.user_count() > 0,
            "roles": list(ROLES),
            "data_roots": [str(p) for p in context.settings.data_roots],
        }

    # Accounts. With no accounts and no API key, a local install stays open; the first account turns sign-in on.

    def sign_in(context: AppContext, request: Request, response: Response, user_id: str) -> None:
        token, hashed = new_token()
        context.db.create_session(hashed, user_id, time.time() + SESSION_DAYS * 86400)
        response.set_cookie(
            SESSION_COOKIE,
            token,
            max_age=SESSION_DAYS * 86400,
            httponly=True,
            samesite="strict",  # never sent with requests from other sites, so no cross-site forgery
            secure=request.url.scheme == "https",
        )

    def me(context: AppContext, request: Request) -> dict[str, Any]:
        identity: Identity | None = request.state.identity
        user = context.db.get_user(identity.user_id) if identity and identity.user_id else None
        return {
            "accounts": context.db.user_count() > 0,
            "role": identity.role if identity else None,
            "via": None if identity is None else "account" if user else "key" if identity.name == "API key" else "open",
            "key_required": bool(context.settings.api_key),
            "user": {key: user[key] for key in ("id", "email", "name")}
            | {"has_password": context.db.user_login(user["email"]) is not None}
            if user
            else None,
        }

    @app.get("/api/auth/me")
    async def auth_me(request: Request, context: Ctx) -> dict[str, Any]:
        return me(context, request)

    @app.post("/api/auth/owner", status_code=201)
    async def create_owner(body: OwnerBody, request: Request, response: Response, context: Ctx) -> dict[str, Any]:
        """The first account. Needs whatever already guards this install: the API key when one is set."""
        if context.db.user_count():
            raise HTTPException(409, "Archie already has an owner; sign in instead")
        identity: Identity | None = request.state.identity
        if identity is None or identity.role != "owner":
            raise HTTPException(401, "enter the admin key first")
        if problem := password_problem(body.password):
            raise HTTPException(422, problem)
        email = body.email.strip().lower()
        user_id = context.db.create_user(email, "owner", body.name.strip(), hash_password(body.password))
        sign_in(context, request, response, user_id)
        context.db.audit(email, "created the owner account", user_id, 201)
        request.state.identity = Identity(email, "owner", user_id)
        return me(context, request)

    @app.post("/api/auth/sign-in")
    async def sign_in_route(body: SignInBody, request: Request, response: Response, context: Ctx) -> dict[str, Any]:
        visitor = request.client.host if request.client else "unknown"
        if not await asyncio.to_thread(context.db.rate_allow, f"sign-in:{visitor}", 10, 60):
            raise HTTPException(429, "Too many attempts. Try again in a minute.", headers={"Retry-After": "60"})
        email = body.email.strip().lower()
        user = context.db.user_login(email)
        stored = user["password_hash"] if user else _DUMMY_HASH
        if not await asyncio.to_thread(check_password, body.password, stored) or user is None:  # scrypt is slow
            context.db.audit(email, "sign-in failed", None, 401)
            raise HTTPException(401, "Wrong email or password.")
        sign_in(context, request, response, user["id"])
        context.db.audit(email, "signed in", user["id"], 200)
        request.state.identity = Identity(email, context.db.get_user(user["id"])["role"], user["id"])  # type: ignore[index]
        return me(context, request)

    @app.get("/api/auth/sso")
    async def sso_choices(context: Ctx) -> list[dict[str, Any]]:
        """The buttons on the sign-in page."""
        return [{"id": s["id"], "name": sso.LABELS[s["kind"]]} for s in context.db.list_sign_in_services()]

    def sign_in_service(context: AppContext, service_id: str) -> dict[str, Any]:
        found = next((s for s in context.db.list_sign_in_services() if s["id"] == service_id), None)
        if found is None:
            raise sso.SsoError("expired", "this sign-in service was removed")
        return found

    def back_to_sign_in(context: AppContext, exc: sso.SsoError) -> RedirectResponse:
        logger.warning("single sign-on: %s (%s)", exc.code, exc)
        response = RedirectResponse(f"/?sign-in={exc.code}", status_code=303)
        response.delete_cookie(SSO_COOKIE, path="/api/auth/sso")
        return response

    @app.get("/api/auth/sso/callback")
    async def sso_finish(
        request: Request, context: Ctx, code: str = "", state: str = "", error: str = ""
    ) -> RedirectResponse:
        try:
            flow = context.services.flow(request.cookies.get(SSO_COOKIE), state)
            if error or not code:
                raise sso.SsoError("cancelled", error[:100])
            service = sign_in_service(context, flow["service"])
            claims = await context.services.finish(service, flow, code)
            user = await asyncio.to_thread(sso.person_for, context.db, service, claims)
        except sso.SsoError as exc:
            if exc.code not in ("expired", "cancelled"):
                context.db.audit(str(exc)[:200], f"single sign-on refused: {exc.code}", None, 401)
            return back_to_sign_in(context, exc)
        response = RedirectResponse("/", status_code=303)
        response.delete_cookie(SSO_COOKIE, path="/api/auth/sso")
        sign_in(context, request, response, user["id"])
        context.db.audit(user["email"], f"signed in with {sso.LABELS[service['kind']]}", user["id"], 200)
        return response

    @app.get("/api/auth/sso/{service_id}")
    async def sso_start(service_id: str, request: Request, context: Ctx) -> RedirectResponse:
        try:
            address, flow = await context.services.start(sign_in_service(context, service_id))
        except sso.SsoError as exc:
            return back_to_sign_in(context, exc)
        response = RedirectResponse(address, status_code=303)
        response.set_cookie(
            SSO_COOKIE,
            flow,
            max_age=sso.FLOW_SECONDS,
            path="/api/auth/sso",
            httponly=True,
            samesite="lax",  # must come back with the redirect from the service
            secure=request.url.scheme == "https",
        )
        return response

    @app.post("/api/auth/sign-out", status_code=204)
    async def sign_out(request: Request, response: Response, context: Ctx) -> None:
        if cookie := request.cookies.get(SESSION_COOKIE):
            context.db.end_sessions(token_hash=token_hash(cookie))
        response.delete_cookie(SESSION_COOKIE)

    @app.get("/api/auth/invite/{token}")
    async def invite(token: str, context: Ctx) -> dict[str, Any]:
        user = context.db.user_by_invite(token_hash(token))
        if user is None:
            raise HTTPException(404, "this invitation has expired or was already used")
        return {"email": user["email"], "joined": bool(user["joined"])}

    @app.post("/api/auth/invite/{token}")
    async def accept_invite(
        token: str, body: JoinBody, request: Request, response: Response, context: Ctx
    ) -> dict[str, Any]:
        user = context.db.user_by_invite(token_hash(token))
        if user is None:
            raise HTTPException(404, "this invitation has expired or was already used")
        if problem := password_problem(body.password):
            raise HTTPException(422, problem)
        name = body.name.strip() or user["name"]
        context.db.update_user(
            user["id"], name=name, password_hash=hash_password(body.password), invite_hash=None, invite_expires=None
        )
        context.db.end_sessions(user_id=user["id"])  # a reset link signs out every other device
        sign_in(context, request, response, user["id"])
        context.db.audit(user["email"], "joined" if not user["joined"] else "reset their password", user["id"], 200)
        request.state.identity = Identity(user["email"], user["role"], user["id"])
        return me(context, request)

    @app.post("/api/auth/password", status_code=204)
    async def change_password(body: PasswordBody, request: Request, response: Response, context: Ctx) -> None:
        identity: Identity | None = request.state.identity
        if identity is None or identity.user_id is None:
            raise HTTPException(401, "sign in first")
        user = context.db.user_login(identity.name)
        if user is None or not check_password(body.current, user["password_hash"]):
            raise HTTPException(403, "The current password is wrong.")
        if problem := password_problem(body.new):
            raise HTTPException(422, problem)
        context.db.update_user(identity.user_id, password_hash=hash_password(body.new))
        context.db.end_sessions(user_id=identity.user_id)
        sign_in(context, request, response, identity.user_id)
        context.db.audit(identity.name, "changed their password", identity.user_id, 204)

    # People (owners only, enforced by the middleware)

    def user_or_404(context: AppContext, user_id: str) -> dict[str, Any]:
        user = context.db.get_user(user_id)
        if user is None:
            raise HTTPException(404, "person not found")
        return user

    def keep_an_owner(context: AppContext, user: dict[str, Any]) -> None:
        if user["role"] == "owner" and not user["disabled"] and context.db.owner_count() <= 1:
            raise HTTPException(409, "Archie needs at least one owner; make someone else an owner first")

    def new_invite(context: AppContext, user_id: str) -> str:
        token, hashed = new_token()
        context.db.update_user(user_id, invite_hash=hashed, invite_expires=time.time() + INVITE_DAYS * 86400)
        return token

    @app.get("/api/users")
    async def users(context: Ctx) -> list[dict[str, Any]]:
        return context.db.list_users()

    @app.post("/api/users", status_code=201)
    async def add_user(body: InviteBody, context: Ctx) -> dict[str, Any]:
        email = body.email.strip().lower()
        if context.db.user_by_email(email):
            raise HTTPException(409, "this person already has an account")
        user_id = context.db.create_user(email, body.role)
        return {"user": context.db.get_user(user_id), "invite_token": new_invite(context, user_id)}

    @app.post("/api/users/{user_id}/invite")
    async def reinvite(user_id: str, context: Ctx) -> dict[str, Any]:
        user_or_404(context, user_id)
        return {"invite_token": new_invite(context, user_id)}

    @app.patch("/api/users/{user_id}")
    async def change_user(user_id: str, body: UserChange, context: Ctx) -> dict[str, Any]:
        user = user_or_404(context, user_id)
        if (body.role and body.role != "owner") or body.disabled:
            keep_an_owner(context, user)
        changes = {key: value for key, value in body.model_dump().items() if value is not None}
        if changes:
            context.db.update_user(user_id, **changes)
        if body.disabled:
            context.db.end_sessions(user_id=user_id)
        return user_or_404(context, user_id)

    @app.delete("/api/users/{user_id}", status_code=204)
    async def remove_user(user_id: str, context: Ctx) -> None:
        keep_an_owner(context, user_or_404(context, user_id))
        context.db.delete_user(user_id)

    # Sign-in services (owners only)

    def public_service(service: dict[str, Any]) -> dict[str, Any]:
        shown = ("id", "kind", "issuer", "client_id", "domains", "created_at")
        return {key: service[key] for key in shown} | {"name": sso.LABELS[service["kind"]]}

    @app.get("/api/sign-in-services")
    async def sign_in_services(context: Ctx) -> list[dict[str, Any]]:
        return [public_service(service) for service in context.db.list_sign_in_services()]

    @app.post("/api/sign-in-services", status_code=201)
    async def add_sign_in_service(body: SignInServiceBody, context: Ctx) -> dict[str, Any]:
        if not context.db.owner_count():
            raise HTTPException(409, "Create the owner account first, so someone can always sign in with a password.")
        try:
            issuer = sso.issuer_for(body.kind, body.address)
            await context.services.discover(issuer)  # a mistyped address fails here, not at someone's first sign-in
        except ValueError as exc:
            raise HTTPException(422, str(exc)) from exc
        except sso.SsoError as exc:
            raise HTTPException(422, f"That sign-in service didn't answer as expected: {exc}.") from exc
        if any(service["issuer"] == issuer for service in context.db.list_sign_in_services()):
            raise HTTPException(409, "This sign-in service is already set up; remove it first to change it.")
        secret = connections.encrypt(context.settings, body.client_secret.strip())
        service_id = context.db.create_sign_in_service(
            body.kind, issuer, body.client_id.strip(), secret, body.app_url, body.domains
        )
        return public_service(sign_in_service(context, service_id))

    @app.delete("/api/sign-in-services/{service_id}", status_code=204)
    async def remove_sign_in_service(service_id: str, context: Ctx) -> None:
        if not context.db.delete_sign_in_service(service_id):
            raise HTTPException(404, "sign-in service not found")

    @app.get("/api/audit")
    async def audit(context: Ctx, limit: int = 100, offset: int = 0) -> list[dict[str, Any]]:
        return context.db.audit_log(max(1, min(limit, 500)), max(0, offset))

    # Scoped API keys (owners): for scripts, other apps and integrations

    @app.get("/api/keys")
    async def list_keys(context: Ctx) -> list[dict[str, Any]]:
        return context.db.list_api_keys()

    @app.post("/api/keys", status_code=201)
    async def create_key(body: KeyBody, request: Request, context: Ctx) -> dict[str, Any]:
        if body.kb_id:
            kb_or_404(context, body.kb_id)
        token = KEY_PREFIX + new_token()[0]
        hashed = token_hash(token)
        identity: Identity = request.state.identity
        key_id = context.db.create_api_key(body.name.strip(), hashed, token[:10], body.kb_id, body.scope, identity.name)
        key = next(row for row in context.db.list_api_keys() if row["id"] == key_id)
        return {"key": key, "token": token}  # the only time the key is ever shown

    @app.delete("/api/keys/{key_id}", status_code=204)
    async def revoke_key(key_id: str, context: Ctx) -> None:
        if not context.db.delete_api_key(key_id):
            raise HTTPException(404, "key not found")

    @app.get("/api/system/folders")
    async def folders(context: Ctx, path: str | None = None) -> dict[str, Any]:
        return await asyncio.to_thread(list_folders, context.settings, path)

    @app.get("/api/setup/models")
    async def setup_models(context: Ctx, preset: str = "balanced") -> dict[str, Any]:
        """Whether a new chatbot's models are ready, and a built-in search model when the usual one is missing."""
        if preset not in PRESETS:
            raise HTTPException(404, "unknown preset")
        config = preset_config(preset)
        stages: dict[str, Any] = {}
        for name in ("embedding", "generation"):
            stage = getattr(config, name)
            ok = await _model_available(context, stage.provider, stage.model)
            stages[name] = {"provider": stage.provider, "model": stage.model, "ok": ok}
        fallback = None
        if not stages["embedding"]["ok"] and await _model_available(context, *LOCAL_EMBEDDING):
            fallback = {"provider": LOCAL_EMBEDDING[0], "model": LOCAL_EMBEDDING[1]}
        try:
            installed = await context.providers.get("ollama").list_models()
        except Exception:
            installed = []
        extra = {"fallback_embedding": fallback, "installed": installed, "answer_options": await answers(context)}
        return stages | extra

    async def answers(context: AppContext) -> list[dict[str, str]]:
        """Chat models of the connections added in Preferences, for 'Writing answers'."""
        added = [c for c in await asyncio.to_thread(_connections, context) if not c["builtin"] and c["chat"]]

        async def models_of(connection: dict[str, Any]) -> list[dict[str, str]]:
            try:
                found = await context.providers.get(connection["id"]).list_models()
            except ProviderError:
                return []  # an unreachable connection simply offers nothing here
            return [{"provider": connection["id"], "name": connection["name"], "model": m} for m in found]

        return [option for group in await asyncio.gather(*map(models_of, added)) for option in group]

    @app.get("/metrics", include_in_schema=False)
    async def metrics(request: Request, context: Ctx) -> Response:
        body, content_type = await asyncio.to_thread(context.metrics.render, request.headers.get("accept", ""))
        return Response(body, media_type=content_type)

    @app.get("/api/slo")
    async def slo(context: Ctx, kb_id: str | None = None) -> dict[str, Any]:
        targets = SloTargets(
            availability=context.settings.slo_availability,
            latency_target=context.settings.slo_latency_target,
            latency_seconds=context.settings.slo_latency_seconds,
            window_days=context.settings.slo_window_days,
        )
        since = time.time() - max(targets.window_days * 86400, 3 * 86400)
        report = evaluate_slos(context.db.slo_rows(kb_id, since), targets)
        recent = time.time() - 86400
        for kb in context.db.list_kbs():
            jobs = context.db.list_jobs(kb["id"], limit=1) if kb_id in (None, kb["id"]) else []
            if jobs and jobs[0]["status"] == "failed" and (jobs[0]["finished_at"] or 0) > recent:
                alert = {"name": "build_failed", "slo": None, "severity": "ticket", "state": "firing"}
                report["alerts"].append(
                    alert | {"kb_id": kb["id"], "job_id": jobs[0]["id"], "detail": jobs[0]["error"]}
                )
        return report

    @app.get("/api/schema")
    async def schema() -> dict[str, Any]:
        return {
            "schema": config_json_schema(),
            "index_stages": list(INDEX_STAGES),
            "presets": [{"name": name, "description": PRESET_DESCRIPTIONS[name]} for name in PRESETS],
            "notes": NOTES,
        }

    @app.get("/api/presets/{name}")
    async def preset(name: str) -> dict[str, Any]:
        if name not in PRESETS:
            raise HTTPException(404, "unknown preset")
        return preset_config(name).model_dump()

    @app.get("/api/models")
    async def models(context: Ctx, provider: str = "ollama") -> dict[str, Any]:
        return {"provider": provider, "models": await context.providers.get(provider).list_models()}

    # Model connections: Claude, OpenAI, Gemini, Ollama or any OpenAI-compatible server

    @app.get("/api/connections")
    async def list_connections(context: Ctx) -> list[dict[str, Any]]:
        return await asyncio.to_thread(_connections, context)

    @app.post("/api/connections", status_code=201)
    async def add_connection(body: ConnectionBody, context: Ctx) -> dict[str, Any]:
        info = connections.KINDS[body.kind]
        base_url = (body.base_url.strip() or info.base_url).rstrip("/")
        if not base_url.startswith(("http://", "https://")):
            raise HTTPException(422, "Enter the server's address, starting with http:// or https://.")
        key = body.api_key.strip() or None
        if info.needs_key and not key:
            raise HTTPException(422, f"{info.label} needs an API key.")
        provider = context.providers.build(body.kind, base_url, key)
        try:
            found = await provider.list_models()  # the live test: a wrong key or address fails here
        except ProviderError as exc:
            raise HTTPException(422, f"Couldn't connect: {exc}") from exc
        finally:
            if close := getattr(provider, "close", None):
                await close()
        taken = {row["name"] for row in _connections(context)}
        name = base = body.name.strip() or info.label
        number = 2
        while name in taken:
            name, number = f"{base} {number}", number + 1
        secret = connections.encrypt(context.settings, key) if key else None
        hint = connections.masked(key) if key else None
        connection_id = context.db.create_connection(body.kind, name, base_url, secret, hint)
        added = next(row for row in _connections(context) if row["id"] == connection_id)
        return {"connection": added, "models": found}

    @app.delete("/api/connections/{connection_id}", status_code=204)
    async def remove_connection(connection_id: str, context: Ctx) -> None:
        if context.db.get_connection(connection_id) is None:
            raise HTTPException(404, "connection not found")
        users = [kb["name"] for kb in context.db.list_kbs() if connection_id in _providers_of(context, kb["id"])]
        if users:
            raise HTTPException(409, f"Used by {', '.join(users)}. Switch them to another model first.")
        context.db.delete_connection(connection_id)
        context.providers.forget(connection_id)

    @app.get("/api/prices")
    async def prices(context: Ctx) -> list[dict[str, Any]]:
        """The answer models chatbots use now that may charge per token, with their price if one is set."""
        names = {row["id"]: row for row in await asyncio.to_thread(_connections, context)}
        used: dict[tuple[str, str], list[str]] = {}
        for kb in context.db.list_kbs():
            generation = context.db.get_config(kb["id"])[1].generation
            used.setdefault((generation.provider, generation.model), []).append(kb["name"])
        return [
            {
                "provider": provider,
                "provider_name": names[provider]["name"],
                "model": model,
                "chatbots": chatbots,
                "price": context.db.model_price(provider, model),
            }
            for (provider, model), chatbots in sorted(used.items())
            if provider in names and names[provider]["kind"] != "ollama"
        ]

    @app.put("/api/prices", status_code=204)
    async def set_price(body: PriceBody, context: Ctx) -> None:
        if (body.input is None) != (body.output is None):
            raise HTTPException(422, "Enter both prices: for text sent to the model and for text it writes.")
        price = (body.input, body.output) if body.input is not None and body.output is not None else None
        context.db.set_model_price(body.provider, body.model, price)

    @app.get("/api/costs")
    async def costs(context: Ctx, days: int = 30) -> dict[str, Any]:
        days = min(max(days, 1), 365)
        return {"days": days, "chatbots": context.db.costs(time.time() - days * 86400)}

    # Connector accounts: owners add them (checked live, secrets encrypted); editors pick one per chatbot

    @app.get("/api/source-accounts")
    async def list_source_accounts(context: Ctx) -> dict[str, Any]:
        kinds = {
            kind: {"label": info.label, "settings": list(info.settings), "secrets": list(info.secrets)}
            for kind, info in ACCOUNT_KINDS.items()
        }
        sources = {name: {"account": c.account, "location": c.location} for name, c in CONNECTORS.items()}
        return {"accounts": context.db.list_source_accounts(), "kinds": kinds, "sources": sources}

    @app.post("/api/source-accounts", status_code=201)
    async def add_source_account(body: SourceAccountBody, context: Ctx) -> dict[str, Any]:
        info = ACCOUNT_KINDS.get(body.kind)
        if info is None:
            raise HTTPException(422, f"unknown account kind '{body.kind}'")
        settings_ = {key: body.settings.get(key, "").strip() for key, _ in info.settings}
        secret = {key: body.secret.get(key, "").strip() for key, _ in info.secrets}
        if not any(secret.values()):
            raise HTTPException(422, f"Enter the {info.secrets[0][1].lower()}.")
        try:
            found = await asyncio.to_thread(info.check, Account(body.kind, settings_, secret))
        except ConnectorError as exc:
            raise HTTPException(422, f"Couldn't connect: {exc}") from exc
        except Exception as exc:  # a driver or SDK error: show what it was, never the secret
            raise HTTPException(422, f"Couldn't connect: {type(exc).__name__}") from exc
        taken = {row["name"] for row in context.db.list_source_accounts()}
        name = base = body.name.strip() or info.label
        number = 2
        while name in taken:
            name, number = f"{base} {number}", number + 1
        first = next((value for value in secret.values() if value), "")
        hint = connections.masked(first) if len(first) < 200 else "key file"
        account_id = context.db.create_source_account(
            body.kind, name, settings_, connections.encrypt(context.settings, json.dumps(secret)), hint
        )
        added = context.db.get_source_account(account_id) or {}
        return {"account": {key: value for key, value in added.items() if key != "secret"}, "found": found}

    @app.delete("/api/source-accounts/{account_id}", status_code=204)
    async def remove_source_account(account_id: str, context: Ctx) -> None:
        if context.db.get_source_account(account_id) is None:
            raise HTTPException(404, "account not found")
        users = [
            kb["name"]
            for kb in context.db.list_kbs()
            if context.db.get_config(kb["id"])[1].source.account == account_id
        ]
        if users:
            raise HTTPException(409, f"Used by {', '.join(users)}. Switch them to another source first.")
        context.db.delete_source_account(account_id)

    # Knowledge bases and configs

    def for_role(request: Request, kb: dict[str, Any]) -> dict[str, Any]:
        """A viewer may ask, not hand the chatbot to others, so the share token is left out."""
        identity: Identity | None = request.state.identity
        return kb if identity and rank(identity.role) >= rank("editor") else kb | {"share_token": None}

    @app.get("/api/kbs")
    async def list_kbs(request: Request, context: Ctx) -> list[dict[str, Any]]:
        return [for_role(request, describe(context, kb)) for kb in context.db.list_kbs()]

    @app.post("/api/kbs", status_code=201)
    async def create_kb(body: CreateKnowledgeBase, context: Ctx) -> dict[str, Any]:
        if body.preset not in PRESETS:
            raise HTTPException(422, f"unknown preset '{body.preset}'")
        if context.db.get_kb_by_name(body.name):
            raise HTTPException(409, "a knowledge base with this name exists")
        config = parse_config(deep_merge(preset_config(body.preset).model_dump(), body.config))
        kb_id = context.db.create_kb(body.name, config)
        return describe(context, kb_or_404(context, kb_id))

    @app.get("/api/kbs/{kb_id}")
    async def get_kb(kb_id: str, request: Request, context: Ctx) -> dict[str, Any]:
        kb = kb_or_404(context, kb_id)
        _, config = context.db.get_config(kb_id)
        return for_role(request, describe(context, kb)) | {"config": config.model_dump()}

    @app.delete("/api/kbs/{kb_id}", status_code=204)
    async def delete_kb(kb_id: str, context: Ctx) -> None:
        kb_or_404(context, kb_id)
        if context.db.active_job(kb_id):
            raise HTTPException(409, "cancel the running build first")
        for name in await asyncio.to_thread(context.index.drop_prefix, f"{kb_id}__"):
            context.db.forget_documents(name)
        context.db.delete_kb(kb_id)
        for folder in (
            context.settings.uploads_dir,
            context.settings.state_dir / "sources",
            context.settings.state_dir / "web",
        ):
            await asyncio.to_thread(shutil.rmtree, folder / kb_id, True)  # uploads and downloaded copies

    @app.post("/api/kbs/{kb_id}/share")
    async def share(kb_id: str, body: ShareBody, context: Ctx) -> dict[str, str | None]:
        kb = kb_or_404(context, kb_id)
        token = kb["share_token"] if body.enabled else None
        if body.enabled and (body.reset or not token):
            token = secrets.token_urlsafe(18)
        context.db.set_share_token(kb_id, token)
        return {"share_token": token}

    @app.get("/api/kbs/{kb_id}/configs")
    async def list_configs(kb_id: str, context: Ctx) -> list[dict[str, Any]]:
        kb_or_404(context, kb_id)
        return context.db.list_versions(kb_id)

    @app.get("/api/kbs/{kb_id}/configs/{version}")
    async def get_config(kb_id: str, version: int, context: Ctx) -> dict[str, Any]:
        kb_or_404(context, kb_id)
        try:
            _, config = context.db.get_config(kb_id, version)
        except KeyError as exc:
            raise HTTPException(404, "version not found") from exc
        return config.model_dump()

    @app.post("/api/kbs/{kb_id}/configs", status_code=201)
    async def save_config(kb_id: str, body: ConfigBody, context: Ctx) -> dict[str, Any]:
        kb = kb_or_404(context, kb_id)
        config = parse_config(body.config)
        if any(group == kb_id or context.db.get_kb(group) is None for group in config.retrieval.groups):
            raise HTTPException(422, "Also search can only name other chatbots that exist.")
        version = context.db.add_config_version(kb_id, config)
        requires_rebuild = config.index_fingerprint() != kb["built_index_hash"]
        if kb["active_collection"] and not requires_rebuild:  # a rebuild re-runs them when it finishes instead
            task = asyncio.create_task(
                rerun(context.db, context.index, context.providers, kb_id, f"settings saved (version {version})")
            )
            background.add(task)
            task.add_done_callback(background.discard)
        return {"version": version, "requires_rebuild": requires_rebuild}

    @app.post("/api/kbs/{kb_id}/configs/validate")
    async def validate_config(kb_id: str, body: ConfigBody, context: Ctx) -> dict[str, Any]:
        kb = kb_or_404(context, kb_id)
        try:
            config = KnowledgeBaseConfig.model_validate(body.config)
        except ValidationError as exc:
            return {"valid": False, "errors": json.loads(exc.json(include_url=False)), "warnings": [], "checks": {}}
        return await _validate(context, kb, config)

    # Builds

    @app.post("/api/kbs/{kb_id}/builds", status_code=202)
    async def start_build(kb_id: str, context: Ctx) -> dict[str, Any]:
        kb = kb_or_404(context, kb_id)
        try:
            job_id = context.db.create_job(kb_id, kb["active_version"], BUILD_STAGES)
        except JobConflictError as exc:
            raise HTTPException(409, f"build {exc.job_id} is already running") from exc
        return {"job_id": job_id}

    @app.get("/api/kbs/{kb_id}/builds")
    async def list_builds(kb_id: str, context: Ctx) -> list[dict[str, Any]]:
        kb_or_404(context, kb_id)
        return context.db.list_jobs(kb_id)

    @app.get("/api/jobs/{job_id}")
    async def get_job(job_id: str, context: Ctx) -> dict[str, Any]:
        job = context.db.get_job(job_id)
        if job is None:
            raise HTTPException(404, "job not found")
        return job

    @app.post("/api/jobs/{job_id}/cancel")
    async def cancel_job(job_id: str, context: Ctx) -> dict[str, bool]:
        if context.db.get_job(job_id) is None:
            raise HTTPException(404, "job not found")
        return {"cancel_requested": context.db.request_cancel(job_id)}

    @app.get("/api/jobs/{job_id}/events")
    async def job_events(job_id: str, context: Ctx) -> StreamingResponse:
        if context.db.get_job(job_id) is None:
            raise HTTPException(404, "job not found")

        async def stream() -> AsyncIterator[str]:
            last = None
            while True:
                job = context.db.get_job(job_id)
                if job is None:
                    return
                snapshot = json.dumps(job, default=str)
                if snapshot != last:
                    last = snapshot
                    yield _sse("job", snapshot)
                if is_terminal(job["status"]):
                    return
                await asyncio.sleep(0.5)

        return _sse_response(stream())

    @app.post("/api/kbs/{kb_id}/uploads", status_code=201)
    async def upload(
        kb_id: str, context: Ctx, files: Annotated[list[UploadFile], File()], replace: bool = False
    ) -> dict[str, Any]:
        """Add files. One whose name is taken is kept beside it as 'name 2', unless ``replace`` is set."""
        kb_or_404(context, kb_id)
        _, config = context.db.get_config(kb_id)
        if config.source.type != "uploads":
            raise HTTPException(409, "set the source type to 'uploads' to add files")
        target = resolve_root(config.source, context.settings, kb_id)
        limit = context.settings.max_upload_mb * 1024 * 1024
        saved = []
        for item in files:
            name = Path(item.filename or "").name
            if not name or Path(name).suffix.lower() not in config.source.file_types:
                raise HTTPException(422, f"'{name}' is not an allowed file type")
            size = 0
            destination = target / name if replace else _free_name(target, name)
            # Swapped in whole, so a failed upload never damages the file it was to replace.
            partial = target / f".{uuid.uuid4().hex}.part"
            try:
                with partial.open("wb") as handle:
                    while block := await item.read(1 << 20):
                        size += len(block)
                        if size > limit:
                            raise HTTPException(413, f"'{name}' exceeds {context.settings.max_upload_mb} MB")
                        handle.write(block)
                partial.replace(destination)
            finally:
                partial.unlink(missing_ok=True)
            saved.append({"name": destination.name, "bytes": size})
        return {"saved": saved}

    @app.delete("/api/kbs/{kb_id}/uploads/{name}", status_code=204)
    async def remove_upload(kb_id: str, name: str, context: Ctx) -> None:
        """Delete an uploaded file; the next build forgets what was read from it."""
        kb_or_404(context, kb_id)
        folder = context.settings.uploads_dir / kb_id
        if name not in {path.name for path in folder.glob("*") if path.is_file()}:
            raise HTTPException(404, "file not found")
        (folder / name).unlink()

    async def suggest(context: AppContext, kb: dict[str, Any], reader: Reader) -> list[str]:
        if not kb["active_collection"]:
            return []
        payloads = await asyncio.to_thread(context.index.sample_payloads, kb["active_collection"], 64)
        hidden = hidden_from(context.db, kb, reader)  # a heading can say as much as its text
        return suggest_questions([p for p in payloads if not hidden.covers(p.get("document_uri"))])

    @app.get("/api/kbs/{kb_id}/suggestions")
    async def suggestions(kb_id: str, request: Request, context: Ctx) -> list[str]:
        return await suggest(context, kb_or_404(context, kb_id), reader_of(request.state.identity))

    @app.get("/api/kbs/{kb_id}/choices")
    async def look_in(kb_id: str, request: Request, context: Ctx) -> dict[str, list[str]]:
        """The folders and kinds of document a question can be limited to."""
        kb = kb_or_404(context, kb_id)
        if not kb["active_collection"]:
            return {"folders": [], "kinds": []}

        def find() -> dict[str, list[str]]:
            hidden = hidden_from(context.db, kb, reader_of(request.state.identity))
            return scope.choices(context.db.document_reports(kb["active_collection"]), hidden)

        return await asyncio.to_thread(find)

    # Who may see which folders (owners only)

    @app.get("/api/kbs/{kb_id}/access")
    async def access(kb_id: str, context: Ctx) -> dict[str, Any]:
        kb = kb_or_404(context, kb_id)
        uris = list(context.db.indexed_documents(kb["active_collection"])) if kb["active_collection"] else []
        rules = context.db.access_rules(kb_id)
        for rule in rules:
            rule["documents"] = sum(inside(uri, rule["folder"]) for uri in uris)  # 0 warns of a renamed folder
        return {"rules": rules, "folders": folder_choices(uris)}

    @app.put("/api/kbs/{kb_id}/access")
    async def set_access(kb_id: str, body: AccessBody, context: Ctx) -> dict[str, Any]:
        kb_or_404(context, kb_id)
        rules = {rule.folder.strip().rstrip("/"): sorted(set(rule.people)) for rule in body.rules}
        if len(rules) != len(body.rules) or "" in rules:
            raise HTTPException(422, "name each folder once")
        known = {user["id"] for user in context.db.list_users()}
        if any(person not in known for people in rules.values() for person in people):
            raise HTTPException(422, "someone on the list no longer has an account")
        context.db.set_access_rules(kb_id, rules)
        return await access(kb_id, context)

    # Documents: how each file was read and chunked, with hand corrections

    def active_collection(context: AppContext, kb_id: str) -> str:
        kb = kb_or_404(context, kb_id)
        if not kb["active_collection"]:
            raise HTTPException(409, "this chatbot has not been built yet")
        return str(kb["active_collection"])

    @app.get("/api/kbs/{kb_id}/documents")
    async def documents(kb_id: str, context: Ctx) -> list[dict[str, Any]]:
        return context.db.document_reports(active_collection(context, kb_id))

    @app.get("/api/kbs/{kb_id}/documents/chunks")
    async def document_chunks(kb_id: str, uri: str, context: Ctx) -> dict[str, Any]:
        collection = active_collection(context, kb_id)
        rows = await asyncio.to_thread(context.index.document_chunks, collection, uri)
        rows = [row for row in rows if row.get("ordinal") != SUMMARY_ORDINAL]  # not the document's own words
        if not rows:
            raise HTTPException(404, "no indexed chunks for that document")
        edits = context.db.chunk_edits(kb_id, uri, str(rows[0].get("content_hash", "")))
        keys = (
            "id",
            "ordinal",
            "text",
            "section",
            "page_start",
            "page_end",
            "content_type",
            "template",
            "token_count",
            "enrichment",
            "excluded",
            "flagged",
        )
        chunks = [{key: row.get(key) for key in keys} | {"edited": row.get("ordinal") in edits} for row in rows]
        return {"uri": uri, "title": rows[0].get("title"), "chunks": chunks}

    @app.get("/api/kbs/{kb_id}/passages/{passage_id}/page")
    async def passage_page(
        kb_id: str, passage_id: uuid.UUID, request: Request, context: Ctx, page: int | None = None
    ) -> Response:
        """The original page a passage comes from, drawn with the passage marked. Only its own pages are served."""
        payload = None
        for owner in [kb_id, *context.db.get_config(kb_or_404(context, kb_id)["id"])[1].retrieval.groups]:
            kb = context.db.get_kb(owner)
            if kb and kb["active_collection"]:
                payload = await asyncio.to_thread(context.index.payload, kb["active_collection"], str(passage_id))
            if payload:
                break
        if not payload or payload.get("excluded"):
            raise HTTPException(404, "passage not found")
        if hidden_from(context.db, kb_or_404(context, owner), reader_of(request.state.identity)).covers(
            payload.get("document_uri")
        ):
            raise HTTPException(404, "passage not found")
        first, last = int(payload.get("page_start") or 1), int(payload.get("page_end") or 1)
        number = first if page is None else page
        if not first <= number <= last:
            raise HTTPException(404, "the passage is not on that page")
        if not can_show(str(payload.get("file_type"))):
            raise HTTPException(415, "only PDFs and images can be shown as pages")
        source = context.db.get_config(owner)[1].source
        try:
            path = await asyncio.to_thread(original_file, source, settings, owner, payload)
            if await asyncio.to_thread(file_hash, path) != payload.get("content_hash"):
                raise PageError("this document has changed since it was last read; update the chatbot to show it")
            image, marked = await context.pages.draw(path, number, str(payload.get("text", "")))
        except (PageError, SourceError) as exc:
            raise HTTPException(404, str(exc)) from exc
        headers = {
            "Cache-Control": "private, max-age=3600",
            "X-Passage-Marked": str(marked).lower(),
            "X-Passage-Pages": f"{first}-{last}",
        }
        return Response(image, media_type="image/png", headers=headers)

    async def reindex_chunk(
        context: AppContext, kb_id: str, collection: str, payload: dict[str, Any], point: str, text: str
    ) -> None:
        """Re-embed one chunk with new text, the same way the builder would, and replace its point."""
        _, config = context.db.get_config(kb_id)
        searchable = embed_text_for(
            str(payload.get("title", "")), str(payload.get("section", "")), text, config.chunking.section_headers
        )
        enrichment = payload.get("enrichment") or {}
        if extra := Enrichment(**enrichment).search_text():
            searchable = f"{extra}\n\n{searchable}"
        vector = (
            await context.providers.get(config.embedding.provider).embed(
                config.embedding.model, [searchable], "document"
            )
        )[0]
        payload = {**payload, "text": text, "token_count": estimate_tokens(text)}
        await asyncio.to_thread(
            context.index.upsert, collection, [(point, vector, bm25_document_vector(searchable), payload)]
        )

    def check_summary(context: AppContext, kb_id: str, collection: str, uri: str) -> None:
        """A summary written before a passage was changed may repeat it, so it is set aside while changes stand."""
        for row in context.index.document_chunks(collection, uri, (SUMMARY_ORDINAL, SUMMARY_ORDINAL)):
            changed = bool(context.db.chunk_edits(kb_id, uri, str(row.get("content_hash", ""))))
            context.index.set_payload(collection, str(row["id"]), {"excluded": changed})

    @app.patch("/api/kbs/{kb_id}/documents/chunks")
    async def edit_chunk(kb_id: str, body: ChunkEditBody, context: Ctx) -> dict[str, Any]:
        collection = active_collection(context, kb_id)
        rows = await asyncio.to_thread(
            context.index.document_chunks, collection, body.uri, (body.ordinal, body.ordinal)
        )
        if not rows:
            raise HTTPException(404, "chunk not found")
        payload = rows[0]
        point = str(payload.pop("id"))
        previous = context.db.chunk_edit(kb_id, body.uri, body.ordinal)
        original = previous["original"] if previous else str(payload.get("text", ""))
        if body.text is not None and body.text != payload.get("text"):
            await reindex_chunk(context, kb_id, collection, payload, point, body.text)
        await asyncio.to_thread(context.index.set_payload, collection, point, {"excluded": body.excluded})
        text = body.text if body.text is not None else (previous["text"] if previous else None)
        context.db.save_chunk_edit(
            kb_id, body.uri, str(payload.get("content_hash", "")), body.ordinal, text, body.excluded, original
        )
        await asyncio.to_thread(check_summary, context, kb_id, collection, body.uri)
        return {"ordinal": body.ordinal, "text": text or payload.get("text"), "excluded": body.excluded}

    @app.delete("/api/kbs/{kb_id}/documents/chunks", status_code=204)
    async def restore_chunk(kb_id: str, uri: str, ordinal: int, context: Ctx) -> None:
        collection = active_collection(context, kb_id)
        previous = context.db.chunk_edit(kb_id, uri, ordinal)
        if previous is None:
            return
        rows = await asyncio.to_thread(context.index.document_chunks, collection, uri, (ordinal, ordinal))
        if rows:
            payload = rows[0]
            point = str(payload.pop("id"))
            if payload.get("text") != previous["original"]:
                await reindex_chunk(context, kb_id, collection, payload, point, previous["original"])
            await asyncio.to_thread(context.index.set_payload, collection, point, {"excluded": False})
        context.db.clear_chunk_edit(kb_id, uri, ordinal)
        await asyncio.to_thread(check_summary, context, kb_id, collection, uri)

    @app.get("/api/kbs/{kb_id}/uploads")
    async def list_uploads(kb_id: str, context: Ctx) -> list[dict[str, Any]]:
        kb_or_404(context, kb_id)
        folder = context.settings.uploads_dir / kb_id
        return (
            [{"name": p.name, "bytes": p.stat().st_size} for p in sorted(folder.glob("[!.]*")) if p.is_file()]
            if folder.is_dir()
            else []
        )

    # Chat

    def answer(context: AppContext, kb_id: str, body: ChatBody, reader: Reader) -> StreamingResponse:
        _, config = context.db.get_config(kb_id)
        allowed = {*BUILTIN_FILTER_FIELDS, *scope.CHOICES, *config.retrieval.filter_fields}
        if unknown := set(body.filters) - allowed:
            raise HTTPException(422, f"cannot filter on {sorted(unknown)}; allowed: {sorted(allowed)}")
        request = ChatRequest(body.query, body.session_id, dict(body.filters), dict(body.profile), reader=reader)

        async def stream() -> AsyncIterator[str]:
            async for event in context.agent.run(kb_id, request):
                yield _sse(event["type"], json.dumps(event))

        return _sse_response(stream())

    @app.post("/api/kbs/{kb_id}/chat")
    async def chat(kb_id: str, body: ChatBody, request: Request, context: Ctx) -> StreamingResponse:
        return answer(context, kb_or_404(context, kb_id)["id"], body, reader_of(request.state.identity))

    @app.post("/api/kbs/{kb_id}/try")
    async def try_out(kb_id: str, body: TryBody, context: Ctx) -> dict[str, Any]:
        """Answer once with another settings version or model, to compare; nothing is saved."""
        kb_or_404(context, kb_id)
        if (body.provider is None) != (body.model is None):
            raise HTTPException(422, "name both a provider and a model, or neither")
        model = (body.provider, body.model) if body.provider and body.model else None
        try:
            return await context.agent.try_out(kb_id, body.query, body.version, model)
        except KeyError as exc:
            raise HTTPException(404, "version not found") from exc

    @app.delete("/api/kbs/{kb_id}/sessions/{session_id}", status_code=204)
    async def clear_session(kb_id: str, session_id: str, context: Ctx) -> None:
        context.db.clear_turns(f"{kb_id}:{session_id}")

    def rate(context: AppContext, kb_id: str, body: FeedbackBody) -> None:
        rating = {"up": 1, "down": -1, None: None}[body.rating]
        if not context.db.set_feedback(kb_id, body.trace_id, rating):
            raise HTTPException(404, "answer not found")

    @app.post("/api/kbs/{kb_id}/feedback", status_code=204)
    async def feedback(kb_id: str, body: FeedbackBody, context: Ctx) -> None:
        rate(context, kb_or_404(context, kb_id)["id"], body)

    # Shared chatbots: anyone with the link may ask questions, and nothing else

    def shared(context: AppContext, token: str) -> dict[str, Any]:
        kb = context.db.get_kb_by_share(token)
        if kb is None:
            raise HTTPException(404, "this chatbot is not shared, or its link was reset")
        return kb

    @app.get("/api/share/{token}")
    async def shared_info(token: str, context: Ctx) -> dict[str, Any]:
        kb = shared(context, token)
        return {"name": kb["name"], "ready": bool(kb["active_collection"]), "documents": kb["document_count"]}

    @app.get("/api/share/{token}/suggestions")
    async def shared_suggestions(token: str, context: Ctx) -> list[str]:
        return await suggest(context, shared(context, token), STRANGER)

    @app.post("/api/share/{token}/chat")
    async def shared_chat(token: str, body: ChatBody, request: Request, context: Ctx) -> StreamingResponse:
        kb = shared(context, token)
        visitor = request.client.host if request.client else "unknown"
        allow = context.db.rate_allow
        if not await asyncio.to_thread(allow, f"share:{token}:{visitor}", settings.share_rate_per_minute, 60):
            raise HTTPException(429, "Too many questions. Try again in a minute.", headers={"Retry-After": "60"})
        # A ceiling across all visitors, so a script rotating addresses can't run up the model bill.
        if not await asyncio.to_thread(allow, f"share-day:{kb['id']}", settings.share_questions_per_day, 86400):
            detail = "This chatbot has answered all the questions it can today. Try again tomorrow."
            raise HTTPException(429, detail, headers={"Retry-After": "3600"})
        return answer(context, kb["id"], body, STRANGER)

    @app.delete("/api/share/{token}/sessions/{session_id}", status_code=204)
    async def shared_clear_session(token: str, session_id: str, context: Ctx) -> None:
        context.db.clear_turns(f"{shared(context, token)['id']}:{session_id}")

    @app.post("/api/share/{token}/feedback", status_code=204)
    async def shared_feedback(token: str, body: FeedbackBody, request: Request, context: Ctx) -> None:
        kb = shared(context, token)
        visitor = request.client.host if request.client else "unknown"
        if not await asyncio.to_thread(context.db.rate_allow, f"share-feedback:{token}:{visitor}", 30, 60):
            raise HTTPException(429, "Too many ratings. Try again in a minute.", headers={"Retry-After": "60"})
        rate(context, kb["id"], body)

    @app.get("/api/gaps")
    async def gaps(context: Ctx, days: int = 30) -> list[dict[str, Any]]:
        since = time.time() - max(1, min(days, 365)) * 86400
        return knowledge_gaps(await asyncio.to_thread(context.db.gap_rows, since))

    # Telemetry and evaluation

    @app.get("/api/traces")
    async def traces(
        context: Ctx, kb_id: str | None = None, outcome: str | None = None, limit: int = 50, offset: int = 0
    ) -> list[dict[str, Any]]:
        return context.db.list_traces(kb_id, outcome, max(1, min(limit, 500)), max(0, offset))

    @app.get("/api/traces/{trace_id}")
    async def trace(trace_id: str, context: Ctx) -> dict[str, Any]:
        record = context.db.get_trace(trace_id)
        if record is None:
            raise HTTPException(404, "trace not found")
        return record

    @app.get("/api/kbs/{kb_id}/questions.csv")
    async def export_questions(kb_id: str, context: Ctx) -> Response:
        name = kb_or_404(context, kb_id)["name"]
        text = await asyncio.to_thread(lambda: questions_csv(context.db.asked_questions(kb_id)))
        filename = quote(f"{name} questions.csv")
        headers = {"Content-Disposition": f"attachment; filename*=UTF-8''{filename}"}
        return Response(text.encode("utf-8-sig"), media_type="text/csv", headers=headers)  # Excel needs the BOM

    @app.delete("/api/kbs/{kb_id}/questions", status_code=204)
    async def erase_questions(kb_id: str, context: Ctx) -> None:
        kb_or_404(context, kb_id)
        await asyncio.to_thread(context.db.erase_questions, kb_id)

    @app.get("/api/kbs/{kb_id}/stats")
    async def stats(kb_id: str, context: Ctx) -> dict[str, Any]:
        kb_or_404(context, kb_id)
        return summarize_traces(context.db.trace_metrics(kb_id))

    @app.post("/api/kbs/{kb_id}/eval")
    async def run_eval(kb_id: str, body: EvalBody, context: Ctx) -> dict[str, Any]:
        kb_or_404(context, kb_id)
        try:
            report = await evaluate(context.db, context.index, context.providers, kb_id, body.items, body.version)
        except (ValueError, KeyError) as exc:
            raise HTTPException(409, str(exc)) from exc
        return context.db.add_eval_run(kb_id, report, "run by hand")

    @app.get("/api/kbs/{kb_id}/eval/runs")
    async def eval_runs(kb_id: str, context: Ctx) -> list[dict[str, Any]]:
        kb_or_404(context, kb_id)
        return context.db.list_eval_runs(kb_id)

    @app.get("/api/kbs/{kb_id}/golden")
    async def golden(kb_id: str, context: Ctx) -> dict[str, Any]:
        kb_or_404(context, kb_id)
        return context.db.get_golden(kb_id) or {"items": [], "updated_at": None}

    @app.put("/api/kbs/{kb_id}/golden")
    async def save_golden(kb_id: str, body: GoldenBody, context: Ctx) -> dict[str, Any]:
        kb_or_404(context, kb_id)
        context.db.set_golden(kb_id, [item.model_dump() for item in body.items])
        return context.db.get_golden(kb_id) or {}

    @app.post("/api/kbs/{kb_id}/golden/draft")
    async def draft_golden(kb_id: str, body: DraftBody, context: Ctx) -> dict[str, Any]:
        kb_or_404(context, kb_id)
        try:
            items = await draft(context.db, context.index, context.providers, kb_id, body.count)
        except (ValueError, ProviderError) as exc:
            raise HTTPException(409, str(exc)) from exc
        return {"items": items}

    mcp = add_gateway(app)

    if settings.ui_dist_dir and (settings.ui_dist_dir / "index.html").is_file():
        _mount_ui(app, settings.ui_dist_dir)
    return app


async def _validate(context: AppContext, kb: dict[str, Any], config: KnowledgeBaseConfig) -> dict[str, Any]:
    checks: dict[str, Any] = {}
    errors: list[dict[str, Any]] = []
    warnings: list[dict[str, str]] = []
    if config.source.type == "website":  # a crawl is a build's job; here only the start page is checked
        try:
            await asyncio.to_thread(probe_site, config.source, context.settings.web_allow_private)
            checks["source"] = {"ok": True, "files": None, "by_type": {}, "megabytes": None}
        except WebError as exc:
            checks["source"] = {"ok": False}
            errors.append({"loc": ["source", "url"], "msg": str(exc)})
    elif config.source.type in CONNECTORS:  # the service is first read by the build
        try:
            await asyncio.to_thread(check_connector, config.source, context.settings, context.db)
            checks["source"] = {"ok": True, "files": None, "by_type": {}, "megabytes": None}
        except SourceError as exc:
            checks["source"] = {"ok": False}
            errors.append({"loc": ["source", "account" if "account" in str(exc) else "location"], "msg": str(exc)})
    else:
        try:
            refs = await asyncio.to_thread(discover, config.source, context.settings, kb["id"], context.db)
            by_type: dict[str, int] = {}
            for ref in refs:
                by_type[ref.path.suffix.lower()] = by_type.get(ref.path.suffix.lower(), 0) + 1
            checks["source"] = {
                "ok": bool(refs),
                "files": len(refs),
                "by_type": by_type,
                "megabytes": round(sum(r.size for r in refs) / 1e6, 2),
            }
            if not refs and not config.retrieval.groups:
                warnings.append({"stage": "source", "msg": "This folder has no supported files yet."})
        except SourceError as exc:
            checks["source"] = {"ok": False}
            errors.append({"loc": ["source", "path"], "msg": str(exc)})

    office = sum(
        count for suffix, count in checks.get("source", {}).get("by_type", {}).items() if suffix in LAYOUT_ONLY
    )
    if office and (config.parsing.engine == "fast" or not layout_available()):
        reason = (
            "the reader is set to fast" if config.parsing.engine == "fast" else "the 'layout' extra is not installed"
        )
        warnings.append(
            {
                "stage": "parsing",
                "msg": f"{office} Word, PowerPoint or Excel file(s) will be skipped: {reason}.",
            }
        )
    by_type = checks.get("source", {}).get("by_type", {})
    for kinds, needed, extra in (
        (IMAGE_TYPES, "rapidocr_onnxruntime", "ocr"),
        (MEDIA_TYPES, "faster_whisper", "audio"),
    ):
        count = sum(n for suffix, n in by_type.items() if suffix in kinds)
        if count and importlib.util.find_spec(needed) is None:
            what = "image(s)" if extra == "ocr" else "audio or video file(s)"
            warnings.append(
                {"stage": "parsing", "msg": f"{count} {what} will be skipped: install the '{extra}' extra."}
            )
    if any(name in config.embedding.model.lower() for name in ENGLISH_EMBEDDING) and kb.get("active_collection"):
        reports = await asyncio.to_thread(context.db.document_reports, kb["active_collection"])
        known = [row["report"]["english"] for row in reports if row["report"].get("english") is not None]
        if known.count(False) * 2 > len(known):
            warnings.append(
                {
                    "stage": "embedding",
                    "msg": f"Most of these documents aren't in English, which {config.embedding.model} mainly knows. "
                    "A multilingual search model such as bge-m3 (Ollama) finds more.",
                }
            )
    if config.enrichment.documents:
        warnings.append({"stage": "enrichment", "msg": "Describing documents makes one model call per document."})
    if requested(config.enrichment):
        stats = context.db.collection_stats(kb["active_collection"]) if kb.get("active_collection") else {}
        estimate = f" (about {stats['chunks']} for the last build)" if stats.get("chunks") else ""
        warnings.append(
            {
                "stage": "enrichment",
                "msg": f"Enrichment makes one model call per passage on the first build{estimate}; "
                "unchanged passages are reused after that.",
            }
        )

    stages = ("embedding", "generation", "enrichment") if config.enrichment.enabled else ("embedding", "generation")
    for stage_name in stages:
        stage = getattr(config, stage_name)
        try:
            found = await _model_available(context, stage.provider, stage.model, quiet=False)
            checks[stage_name] = {"ok": found, "model": stage.model}
            if not found:
                errors.append(
                    {"loc": [stage_name, "model"], "msg": f"'{stage.model}' is not available at {stage.provider}"}
                )
        except Exception as exc:
            checks[stage_name] = {"ok": False, "model": stage.model}
            errors.append({"loc": [stage_name, "provider"], "msg": f"{stage.provider} unreachable: {exc}"})

    if not context.index.capabilities()["hnsw"]:
        warnings.append(
            {
                "stage": "index",
                "msg": "Built-in search mode scans every passage (brute force), so the speed settings below "
                "only apply with a Qdrant server.",
            }
        )
    if config.rerank.enabled and context.settings.rerank_provider == "none":
        warnings.append(
            {
                "stage": "rerank",
                "msg": "Re-scoring is on, but the server has it switched off (RAG_RERANK_PROVIDER=none).",
            }
        )
    requires_rebuild = config.index_fingerprint() != kb["built_index_hash"]
    return {
        "valid": not errors,
        "errors": errors,
        "warnings": warnings,
        "checks": checks,
        "requires_rebuild": requires_rebuild,
    }


async def _model_available(context: AppContext, provider: str, model: str, quiet: bool = True) -> bool:
    """Whether ``provider`` serves ``model`` (Ollama tags count: 'qwen3.5' matches 'qwen3.5:9b')."""
    try:
        available = await context.providers.get(provider).list_models()
    except Exception:
        if quiet:
            return False
        raise
    return any(m == model or m.startswith(model + ":") for m in available)


def summarize_traces(rows: list[dict[str, Any]]) -> dict[str, Any]:
    if not rows:
        return {"requests": 0}
    totals = sorted(row["total_ms"] for row in rows)
    first_tokens = sorted(row["ttft_ms"] for row in rows if row["ttft_ms"] is not None)

    def rate(predicate: Any) -> float:
        return round(sum(1 for row in rows if predicate(row)) / len(rows), 4)

    return {
        "requests": len(rows),
        "latency_p50_ms": round(statistics.median(totals), 1),
        "latency_p95_ms": round(totals[int(0.95 * (len(totals) - 1))], 1),
        "ttft_p50_ms": round(statistics.median(first_tokens), 1) if first_tokens else None,
        "cache_hit_rate": rate(lambda r: r["cache_hit"]),
        "abstain_rate": rate(lambda r: r["outcome"] == "abstained"),
        "error_rate": rate(lambda r: r["outcome"] == "error"),
        "verify_fail_rate": rate(lambda r: r["verify"] == "fail"),
    }


def questions_csv(rows: list[dict[str, Any]]) -> str:
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(["Asked", "Question", "Outcome", "Seconds", "Confidence", "Rating", "Cost (USD)", "Settings"])
    for row in rows:
        # A visitor chooses this text, and a spreadsheet would run it as a formula.
        question = "'" + row["query"] if row["query"].lstrip()[:1] in ("=", "+", "-", "@") else row["query"]
        asked = datetime.fromtimestamp(row["created_at"], UTC).isoformat(timespec="seconds")
        rating = {1: "helpful", -1: "not helpful"}.get(row["feedback"], "")
        seconds = round(row["total_ms"] / 1000, 2)
        writer.writerow(
            [asked, question, row["outcome"], seconds, row["confidence"], rating, row["cost"], row["config_version"]]
        )
    return out.getvalue()


def knowledge_gaps(rows: list[dict[str, Any]], top: int = 10) -> list[dict[str, Any]]:
    """The questions most often left unanswered or rated unhelpful, per chatbot: what the documents lack."""
    groups: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:  # newest first, so each group keeps its latest wording
        key = (row["kb_id"], " ".join(row["query"].lower().split()).rstrip("?.! "))
        group = groups.setdefault(
            key,
            {"kb_id": row["kb_id"], "question": row["query"], "asked": 0, "unanswered": 0, "unhelpful": 0,
             "last_asked": row["created_at"]},
        )  # fmt: skip
        group["asked"] += 1
        group["unanswered"] += row["outcome"] == "abstained"
        group["unhelpful"] += row["feedback"] == -1
    return sorted(groups.values(), key=lambda g: (-g["asked"], -g["last_asked"]))[:top]


def _providers_of(context: AppContext, kb_id: str) -> set[str]:
    _, config = context.db.get_config(kb_id)
    return {config.embedding.provider, config.generation.provider, config.enrichment.provider}


def _connections(context: AppContext) -> list[dict[str, Any]]:
    """Everything a chatbot can run on: the built-ins, then the connections added in the app (keys never leave)."""
    settings = context.settings
    rows: list[dict[str, Any]] = [
        {"id": "fastembed", "kind": "builtin", "name": "Archie's built-in search model", "base_url": "",
         "builtin": True, "chat": False, "embeddings": True, "key_hint": None, "readable": True},
        {"id": "ollama", "kind": "ollama", "name": "Ollama", "base_url": settings.ollama_url,
         "builtin": True, "chat": True, "embeddings": True, "key_hint": None, "readable": True},
    ]  # fmt: skip
    if settings.openai_api_key:
        rows.append(
            {"id": "openai", "kind": "openai", "name": "OpenAI-compatible (from settings)",
             "base_url": settings.openai_base_url, "builtin": True, "chat": True, "embeddings": True,
             "key_hint": connections.masked(settings.openai_api_key), "readable": True}
        )  # fmt: skip
    for row in context.db.list_connections():
        info = connections.KINDS.get(row["kind"], connections.KINDS["compatible"])
        readable = not row["api_key"] or connections.decrypt(settings, row["api_key"]) is not None
        rows.append(
            {"id": row["id"], "kind": row["kind"], "name": row["name"], "base_url": row["base_url"],
             "builtin": False, "chat": info.chat, "embeddings": info.embeddings, "key_hint": row["key_hint"],
             "readable": readable}
        )  # fmt: skip
    return rows


def _sse(event: str, data: str) -> str:
    return f"event: {event}\ndata: {data}\n\n"


def _sse_response(stream: AsyncIterator[str]) -> StreamingResponse:
    return StreamingResponse(
        stream, media_type="text/event-stream", headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
    )


def _security_headers(path: str) -> dict[str, str]:
    """The headers nginx sends in the split setup; shared chatbots may be framed by any site (the widget)."""
    shared = path.startswith("/share/")
    ancestors = "*" if shared else "'none'"
    headers = {
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; style-src 'self' 'unsafe-inline'; "
        f"connect-src 'self'; frame-ancestors {ancestors}",
    }
    return headers if shared else headers | {"X-Frame-Options": "DENY"}


def _free_name(folder: Path, name: str) -> Path:
    """``name`` in ``folder``, or 'name 2.pdf', 'name 3.pdf'... when taken (as the Finder names copies)."""
    candidate, stem, suffix, number = folder / name, Path(name).stem, Path(name).suffix, 2
    while candidate.exists():
        candidate, number = folder / f"{stem} {number}{suffix}", number + 1
    return candidate


def _is_local(request: Request) -> bool:
    """The client is this machine or a private network (after trusted proxies are resolved)."""
    host = request.client.host if request.client else ""
    try:
        return ipaddress.ip_address(host).is_private
    except ValueError:
        return True  # not an IP address: a Unix socket or the test client, never a remote visitor


def _mount_ui(app: FastAPI, dist: Path) -> None:
    @app.middleware("http")
    async def secure_pages(request: Request, call_next: Any) -> Any:
        response = await call_next(request)
        if not request.url.path.startswith("/api/"):
            response.headers.update(_security_headers(request.url.path))
        return response

    app.mount("/assets", StaticFiles(directory=dist / "assets"), name="assets")
    index_html = dist / "index.html"
    safe_name = re.compile(r"^[\w.-]+$")

    @app.get("/{path:path}", include_in_schema=False)
    async def spa(path: str) -> FileResponse:
        if path.startswith(("api/", "v1/")):
            raise HTTPException(404)
        candidate = dist / path
        if safe_name.match(path) and candidate.is_file():
            return FileResponse(candidate)
        return FileResponse(index_html)
