"""The OpenAI-compatible endpoint (H1) and MCP server (E1), used by their real client libraries over HTTP."""

from __future__ import annotations

import logging
import shutil
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any

import httpx
import httpx2
import openai
import pytest
import uvicorn
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from ragkit.api import create_app
from ragkit.gateway import Message, find_chatbot, place, to_request
from ragkit.settings import Settings
from tests.conftest import SAMPLE_DIR, FakeRegistry, kb_overrides
from tests.test_api import COMPOST_Q

OFF_TOPIC = "Who won the 1998 football world cup?"


@dataclass
class Live:
    url: str
    admin: httpx.Client
    registry: FakeRegistry
    garden: str
    draft: str

    def key(self, kb_id: str | None) -> str:
        body = {"name": "client", "kb_id": kb_id, "scope": "ask"}
        return str(self.admin.post("/api/keys", json=body).raise_for_status().json()["token"])

    def openai(self, key: str) -> openai.OpenAI:
        return openai.OpenAI(base_url=f"{self.url}/v1", api_key=key, max_retries=0)

    def mcp(self, key: str) -> Client:
        http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {key}"}, timeout=30)
        return Client(streamable_http_client(f"{self.url}/mcp", http_client=http))


@pytest.fixture(scope="module")
def live(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Live]:
    """One running server for the module; the garden chatbot's cache is off so tests don't answer each other."""
    root = tmp_path_factory.mktemp("gateway")
    corpus, registry = root / "data" / "sample", FakeRegistry()
    shutil.copytree(SAMPLE_DIR, corpus)
    app = create_app(
        Settings(
            state_dir=root / "state",
            data_roots=[root / "data"],
            qdrant_mode="embedded",
            rerank_provider="fastembed",
            api_key="s3cret",
        ),
        providers=registry,  # type: ignore[arg-type]
        in_process_worker=True,
    )
    server = uvicorn.Server(uvicorn.Config(app, port=0, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 30
    while not server.started:
        assert time.time() < deadline, "server did not start"
        time.sleep(0.05)
    url = f"http://127.0.0.1:{server.servers[0].sockets[0].getsockname()[1]}"
    with httpx.Client(base_url=url, headers={"Authorization": "Bearer s3cret"}, timeout=30) as admin:

        def create(name: str) -> str:
            body = {"name": name, "config": kb_overrides(corpus, cache={"enabled": False})}
            return str(admin.post("/api/kbs", json=body).raise_for_status().json()["id"])

        garden, draft = create("Garden help"), create("Unbuilt")
        job = admin.post(f"/api/kbs/{garden}/builds").raise_for_status().json()["job_id"]
        while (status := admin.get(f"/api/jobs/{job}").json()["status"]) not in ("completed", "failed"):
            assert time.time() < deadline + 60, status
            time.sleep(0.1)
        assert status == "completed"
        yield Live(url, admin, registry, garden, draft)
    server.should_exit = True
    thread.join(10)


def test_openai_client_lists_chatbots_and_gets_a_cited_answer(live: Live) -> None:
    client = live.openai(live.key(None))
    assert {(m.id, m.to_dict()["name"]) for m in client.models.list()} == {
        (live.garden, "Garden help"),
        (live.draft, "Unbuilt"),
    }
    reply = client.chat.completions.create(
        model="garden HELP", messages=[{"role": "system", "content": "x"}, {"role": "user", "content": COMPOST_Q}]
    )
    text = reply.choices[0].message.content or ""
    assert "[S1]" in text and "Sources:\n- [S1] home-composting-guide.md" in text
    assert reply.choices[0].finish_reason == "stop" and reply.model == live.garden
    assert reply.usage and reply.usage.prompt_tokens == 100 and reply.usage.completion_tokens > 0


def test_streaming_adds_up_to_the_same_answer(live: Live) -> None:
    client = live.openai(live.key(None))
    messages: list[Any] = [{"role": "user", "content": COMPOST_Q}]
    stream = client.chat.completions.create(
        model=live.garden, messages=messages, stream=True, stream_options={"include_usage": True}
    )
    chunks = list(stream)
    text = "".join(c.choices[0].delta.content or "" for c in chunks if c.choices)
    assert len([c for c in chunks if c.choices and c.choices[0].delta.content]) > 5  # token by token, not one block
    assert "Sources:\n- [S1] home-composting-guide.md" in text
    assert chunks[-2].choices[0].finish_reason == "stop"
    assert chunks[-1].usage and chunks[-1].usage.total_tokens > 100


def test_follow_up_uses_the_history_the_client_sends(live: Live) -> None:
    live.openai(live.key(None)).chat.completions.create(
        model=live.garden,
        messages=[
            {"role": "user", "content": COMPOST_Q},
            {"role": "assistant", "content": "Keep a balance of greens and browns [S1]."},
            {"role": "user", "content": [{"type": "text", "text": "What about it in winter?"}]},
        ],
    )
    condense = next(c[-1]["content"] for c in live.registry.provider.chat_calls if "standalone" in c[-1]["content"])
    assert COMPOST_Q in condense and "greens and browns" in condense and "What about it in winter?" in condense


def test_declines_with_the_closest_passages(live: Live) -> None:
    reply = live.openai(live.key(None)).chat.completions.create(
        model=live.garden, messages=[{"role": "user", "content": OFF_TOPIC}]
    )
    text = reply.choices[0].message.content or ""
    assert reply.to_dict()["archie"]["outcome"] == "abstained"  # type: ignore[index]
    assert "Sources:" not in text


def test_errors_reach_the_client_as_openai_errors(live: Live) -> None:
    client = live.openai(live.key(None))

    def ask(model: str, *messages: Any, **extra: Any) -> Any:
        return client.chat.completions.create(model=model, messages=list(messages), **extra)

    question = {"role": "user", "content": COMPOST_Q}
    with pytest.raises(openai.NotFoundError, match="Garden help"):  # names what is available
        ask("gpt-4o", question)
    with pytest.raises(openai.BadRequestError):
        ask(live.garden, question, {"role": "assistant", "content": "an answer, not a question"})
    with pytest.raises(openai.BadRequestError, match="4000"):
        ask(live.garden, {"role": "user", "content": "x" * 4001})
    with pytest.raises(openai.InternalServerError, match="not been built"):
        ask(live.draft, question)
    with pytest.raises(openai.APIError, match="not been built"):
        list(ask(live.draft, question, stream=True))
    with pytest.raises(openai.AuthenticationError):
        live.openai("rk_wrong").models.list()


def test_a_key_for_one_chatbot_sees_and_asks_only_that_one(live: Live) -> None:
    client = live.openai(live.key(live.draft))
    assert [m.id for m in client.models.list()] == [live.draft]
    for ref in (live.garden, "Garden help"):
        with pytest.raises(openai.NotFoundError) as refused:
            client.chat.completions.create(model=ref, messages=[{"role": "user", "content": COMPOST_Q}])
        assert "Available: Unbuilt" in str(refused.value)  # the other chatbot isn't revealed


async def test_mcp_client_asks_searches_and_lists(live: Live) -> None:
    async with live.mcp(live.key(None)) as client:
        tools = {tool.name for tool in (await client.list_tools()).tools}
        assert tools == {"list_chatbots", "ask", "search"}
        listed = (await client.call_tool("list_chatbots", {})).structured_content
        assert listed and {c["name"]: c["documents"] for c in listed["result"]} == {"Garden help": 3, "Unbuilt": 0}

        arguments = {"chatbot_name": "Garden help", "question": COMPOST_Q}
        answer = (await client.call_tool("ask", arguments)).structured_content
        assert answer and answer["outcome"] == "answered" and "[S1]" in answer["answer"]
        assert answer["sources"][0]["place"].startswith("home-composting-guide.md")

        asked = len(live.registry.provider.chat_calls)
        found = (await client.call_tool("search", arguments)).structured_content
        assert found and "compost" in found["result"][0]["text"].lower()
        assert len(live.registry.provider.chat_calls) == asked  # searching never calls the chat model

        off_topic = await client.call_tool("ask", {**arguments, "question": OFF_TOPIC})
        assert off_topic.structured_content and off_topic.structured_content["outcome"] == "abstained"


async def test_mcp_keeps_to_the_keys_chatbot_and_refuses_strangers(live: Live) -> None:
    async with live.mcp(live.key(live.draft)) as client:
        listed = (await client.call_tool("list_chatbots", {})).structured_content
        assert listed and [c["name"] for c in listed["result"]] == ["Unbuilt"]
        for tool in ("ask", "search"):
            refused = await client.call_tool(tool, {"chatbot_name": live.garden, "question": COMPOST_Q})
            assert refused.is_error and "no chatbot" in refused.content[0].text  # type: ignore[union-attr]
        unbuilt = await client.call_tool("ask", {"chatbot_name": "Unbuilt", "question": COMPOST_Q})
        assert unbuilt.is_error and "not been built" in unbuilt.content[0].text  # type: ignore[union-attr]
    assert httpx.post(f"{live.url}/mcp", json={}, headers={"Authorization": "Bearer rk_wrong"}).status_code == 401
    assert httpx.get(f"{live.url}/v1/models").status_code == 401


def test_adding_the_mcp_server_leaves_logging_alone(settings: Settings, registry: FakeRegistry) -> None:
    root = logging.getLogger()
    before = root.handlers[:], root.level
    root.handlers.clear()  # as in a fresh process, where the SDK would install its own
    try:
        create_app(settings, providers=registry)  # type: ignore[arg-type]
        assert root.handlers == []
    finally:
        root.handlers[:], root.level = before


def test_history_pairs_and_places() -> None:
    def said(*turns: tuple[str, str]) -> list[Message]:
        return [Message(role=role, content=text) for role, text in turns]

    request = to_request(said(("assistant", "Hello!"), ("user", "a"), ("user", "b"), ("assistant", "c"), ("user", "d")))
    assert request and request.query == "d" and request.history == [("b", "c")]
    assert to_request(said(("system", "be nice"))) is None and to_request(said(("user", "  "))) is None
    assert place({"file": "a.pdf", "page_start": 3, "page_end": 5, "section": "Fees"}) == "a.pdf, pp. 3-5, Fees"
    assert place({"file": "a.pdf", "page_start": 3, "page_end": 3}) == "a.pdf, p. 3"


def test_two_chatbots_with_one_name_need_an_id(monkeypatch: pytest.MonkeyPatch) -> None:
    kbs = [{"id": "kb_1", "name": "Help"}, {"id": "kb_2", "name": "help"}]
    monkeypatch.setattr("ragkit.gateway.visible_chatbots", lambda _: kbs)
    assert find_chatbot(None, "kb_2")["id"] == "kb_2"  # type: ignore[arg-type]
    with pytest.raises(LookupError, match=r"kb_1.*kb_2"):
        find_chatbot(None, "Help")  # type: ignore[arg-type]
