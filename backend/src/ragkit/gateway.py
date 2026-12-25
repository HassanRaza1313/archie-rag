"""Chatbots for other software: an OpenAI-compatible endpoint (``/v1``) and an MCP server (``/mcp``).

Both answer through the same agent as the app, so checks, abstaining and traces are the same. The caller is the
identity the API's middleware found: a key limited to one chatbot sees and asks only that one.
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING, Any, Literal

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse
from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import BaseModel, Field

from ragkit import __version__
from ragkit.access import Reader
from ragkit.accounts import reader_of
from ragkit.agent import ChatRequest

if TYPE_CHECKING:
    from ragkit.api import AppContext

MAX_QUESTION = 4000


class UnknownChatbotError(LookupError):
    pass


def visible_chatbots(request: Request) -> list[dict[str, Any]]:
    context: AppContext = request.app.state.context
    only = request.state.identity.kb_id
    return [kb for kb in context.db.list_kbs() if only in (None, kb["id"])]


def find_chatbot(request: Request, ref: str) -> dict[str, Any]:
    """A chatbot this caller may use, by id or by name."""
    kbs = visible_chatbots(request)
    wanted = ref.strip().lower()
    found = [kb for kb in kbs if kb["id"] == ref] or [kb for kb in kbs if kb["name"].lower() == wanted]
    if len(found) == 1:
        return found[0]
    if found:
        raise UnknownChatbotError(f"several chatbots are called '{ref}'; use an id: {[kb['id'] for kb in found]}")
    names = ", ".join(f"{kb['name']} ({kb['id']})" for kb in kbs) or "none"
    raise UnknownChatbotError(f"no chatbot '{ref}'. Available: {names}")


def place(source: dict[str, Any]) -> str:
    """Where a source is, in words: file, page and section."""
    first, last = source.get("page_start"), source.get("page_end")
    pages = None
    if first:
        pages = f"p. {first}" if last in (None, first) else f"pp. {first}-{last}"
    return ", ".join(part for part in (source.get("file"), pages, source.get("section")) if part)


def source_list(citations: list[dict[str, Any]]) -> str:
    """The sources as text, so a client that knows nothing about Archie still shows them."""
    if not citations:
        return ""
    title = "Closest passages" if citations[0].get("closest") else "Sources"
    return f"\n\n{title}:\n" + "\n".join(f"- [{c['label']}] {place(c)}" for c in citations)


# OpenAI-compatible chat completions


class TextPart(BaseModel):
    type: str
    text: str = ""


class Message(BaseModel):
    role: str
    content: str | list[TextPart] | None = None

    @property
    def text(self) -> str:
        if isinstance(self.content, list):
            return "\n".join(part.text for part in self.content if part.type == "text")
        return self.content or ""


class StreamOptions(BaseModel):
    include_usage: bool = False


class CompletionBody(BaseModel):
    """The parts of an OpenAI request Archie uses. Sampling settings and system messages are ignored: how a
    chatbot answers is its owner's choice, not the caller's."""

    model: str
    messages: list[Message] = Field(min_length=1, max_length=500)
    stream: bool = False
    stream_options: StreamOptions | None = None


def openai_error(status: int, message: str, code: str) -> JSONResponse:
    kind = "server_error" if status >= 500 else "invalid_request_error"
    return JSONResponse({"error": {"message": message, "type": kind, "param": None, "code": code}}, status)


def to_request(messages: list[Message]) -> ChatRequest | None:
    """The last user message as the question, and the exchanges before it as its history."""
    turns = [m for m in messages if m.role in ("user", "assistant")]
    if not turns or turns[-1].role != "user" or not turns[-1].text.strip():
        return None
    history, asked = [], None
    for message in turns[:-1]:
        if message.role == "user":
            asked = message.text
        elif asked is not None:
            history.append((asked, message.text))
            asked = None
    return ChatRequest(turns[-1].text, history=history)


def _usage(done: dict[str, Any]) -> dict[str, int]:
    prompt, completion = (int((done.get("tokens") or {}).get(key) or 0) for key in ("prompt", "completion"))
    return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion}


def _add_openai(app: FastAPI) -> None:
    @app.get("/v1/models")
    async def models(request: Request) -> dict[str, Any]:
        kbs = await asyncio.to_thread(visible_chatbots, request)
        data = [
            {
                "id": kb["id"],
                "object": "model",
                "created": int(kb["created_at"]),
                "owned_by": "archie",
                "name": kb["name"],
            }
            for kb in kbs
        ]
        return {"object": "list", "data": data}

    @app.post("/v1/chat/completions")
    async def completions(body: CompletionBody, request: Request) -> Response:
        try:
            kb = await asyncio.to_thread(find_chatbot, request, body.model)
        except UnknownChatbotError as exc:
            return openai_error(404, str(exc), "model_not_found")
        question = to_request(body.messages)
        if question is None:
            return openai_error(400, "the last message must be a question from the user", "invalid_messages")
        if len(question.query) > MAX_QUESTION:
            return openai_error(400, f"questions are limited to {MAX_QUESTION} characters", "question_too_long")

        question.reader = reader_of(request.state.identity)
        context: AppContext = request.app.state.context
        head = {"id": f"chatcmpl-{uuid.uuid4().hex}", "created": int(time.time()), "model": kb["id"]}
        events = context.agent.run(kb["id"], question)

        if not body.stream:
            text, done = "", {}
            async for event in events:
                if event["type"] == "token":
                    text += event["text"]
                elif event["type"] == "error":
                    return openai_error(502, event["message"], "answer_failed")
                elif event["type"] == "done":
                    done = event
            message = {"role": "assistant", "content": text.strip() + source_list(done["citations"])}
            choice = {"index": 0, "message": message, "finish_reason": "stop"}
            return JSONResponse(
                {**head, "object": "chat.completion", "choices": [choice], "usage": _usage(done), "archie": done}
            )

        async def stream() -> AsyncIterator[str]:
            def chunk(delta: dict[str, Any], finish: str | None = None, **extra: Any) -> str:
                choice = {"index": 0, "delta": delta, "finish_reason": finish}
                payload = {**head, "object": "chat.completion.chunk", "choices": [choice], **extra}
                return f"data: {json.dumps(payload)}\n\n"

            yield chunk({"role": "assistant", "content": ""})
            async for event in events:
                if event["type"] == "token":
                    yield chunk({"content": event["text"]})
                elif event["type"] == "error":
                    error = {"message": event["message"], "type": "server_error", "code": "answer_failed"}
                    yield f"data: {json.dumps({'error': error})}\n\n"
                    return
                elif event["type"] == "done":
                    if sources := source_list(event["citations"]):
                        yield chunk({"content": sources})
                    yield chunk({}, "stop", archie=event)
                    if body.stream_options and body.stream_options.include_usage:
                        usage = {**head, "object": "chat.completion.chunk", "choices": [], "usage": _usage(event)}
                        yield f"data: {json.dumps(usage)}\n\n"
            yield "data: [DONE]\n\n"

        headers = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
        return StreamingResponse(stream(), media_type="text/event-stream", headers=headers)


# MCP server


class Chatbot(BaseModel):
    id: str
    name: str
    documents: int


class Passage(BaseModel):
    label: str
    place: str = Field(description="File, page and section the passage comes from")
    date: str | None = Field(description="When the document was last changed, if known")
    text: str
    relevance: float


class Answer(BaseModel):
    answer: str
    outcome: Literal["answered", "abstained"] = Field(
        description="'abstained' means the documents do not answer the question"
    )
    sources: list[Passage]


def _passage(source: dict[str, Any]) -> Passage:
    return Passage(
        label=source["label"],
        place=place(source),
        date=source.get("date"),
        text=source["text"],
        relevance=source.get("relevance") or 0.0,
    )


def _add_mcp(app: FastAPI) -> MCPServer:
    server = MCPServer(
        "archie",
        title="Archie",
        version=__version__,
        log_level=None,  # logging is Archie's own (telemetry.py); the SDK would replace the root handlers
        instructions="Chatbots over an organisation's own documents. List them, then ask one a question for a "
        "checked answer with sources, or search one for the passages themselves.",
    )
    read_only = ToolAnnotations(read_only_hint=True, open_world_hint=False)

    def http(ctx: Context) -> Request:
        request = ctx.request_context.request
        assert isinstance(request, Request)  # served over HTTP only
        return request

    async def chatbot(ctx: Context, ref: str) -> dict[str, Any]:
        try:
            return await asyncio.to_thread(find_chatbot, http(ctx), ref)
        except UnknownChatbotError as exc:
            raise ToolError(str(exc)) from exc

    def reader(ctx: Context) -> Reader:
        return reader_of(http(ctx).state.identity)

    def checked(question: str) -> str:
        if not question.strip() or len(question) > MAX_QUESTION:
            raise ToolError(f"ask a question of 1 to {MAX_QUESTION} characters")
        return question

    @server.tool(title="List chatbots", annotations=read_only)
    async def list_chatbots(ctx: Context) -> list[Chatbot]:
        """The chatbots you can ask, each over its own set of documents."""
        kbs = await asyncio.to_thread(visible_chatbots, http(ctx))
        return [Chatbot(id=kb["id"], name=kb["name"], documents=kb["document_count"]) for kb in kbs]

    @server.tool(title="Ask a chatbot", annotations=read_only)
    async def ask(chatbot_name: str, question: str, ctx: Context) -> Answer:
        """Ask one chatbot (by name or id) a self-contained question. Returns an answer from its documents, with
        [S1]-style citations and the cited passages, or says the documents don't answer it."""
        kb = await chatbot(ctx, chatbot_name)
        text = ""
        context: AppContext = http(ctx).app.state.context
        async for event in context.agent.run(kb["id"], ChatRequest(checked(question), reader=reader(ctx))):
            if event["type"] == "token":
                text += event["text"]
            elif event["type"] == "error":
                raise ToolError(event["message"])
            elif event["type"] == "done":
                sources = [_passage(c) for c in event["citations"]]
                outcome: Literal["answered", "abstained"] = (
                    "abstained" if event["outcome"] == "abstained" else "answered"
                )  # cached or not
                return Answer(answer=text.strip(), outcome=outcome, sources=sources)
        raise ToolError("the answer stopped early; try again")

    @server.tool(title="Search documents", annotations=read_only)
    async def search(chatbot_name: str, question: str, ctx: Context) -> list[Passage]:
        """The passages of a chatbot's documents (by name or id) that best match a question, best first, without
        writing an answer. Use it to read the evidence yourself."""
        kb = await chatbot(ctx, chatbot_name)
        context: AppContext = http(ctx).app.state.context
        return [_passage(s) for s in await context.agent.search(kb["id"], checked(question), reader(ctx))]

    # Archie's own middleware decides who gets in, on whatever host name it is served, so the SDK's localhost-only
    # check is off. Stateless: any API process can serve any call.
    served = server.streamable_http_app(
        stateless_http=True,
        json_response=True,
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    app.router.routes.extend(served.routes)
    return server


def add_gateway(app: FastAPI) -> MCPServer:
    """Add both to the app. The caller runs the returned server's session manager for the app's lifetime."""
    _add_openai(app)
    return _add_mcp(app)
