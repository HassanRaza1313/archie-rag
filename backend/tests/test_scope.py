"""Describing documents and limiting a question to some of them (E3, E4)."""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from ragkit.access import NOTHING, Hidden
from ragkit.api import create_app
from ragkit.config import KnowledgeBaseConfig
from ragkit.scope import may_name_document, named
from ragkit.settings import Settings
from tests.conftest import FakeRegistry, default_script
from tests.test_api import build, chat, create_kb

SUMMARY = "Explains how staff book parking and who approves it."


def describing(messages: list[dict[str, str]]) -> str:
    prompt = messages[-1]["content"]
    if "Describe this document" in prompt:
        kind = "contract" if "supplier agrees" in prompt else "Policy"
        return "Sure! " + json.dumps({"kind": kind, "summary": SUMMARY if "parking" in prompt else "Something else."})
    return default_script(messages)


@pytest.fixture
def client(settings: Settings, registry: FakeRegistry, tmp_path: Path, corpus: Path) -> Iterator[TestClient]:
    for path in corpus.glob("*"):
        path.unlink()
    for folder, amount in (("berlin", "ninety"), ("lyon", "forty")):
        (corpus / folder).mkdir()
        (corpus / folder / "parking-rules.md").write_text(
            f"# Parking in {folder.title()}\n\n## Permits\n\nA parking permit at this office costs {amount} euros per "
            f"month and is paid by the employee.\n\n## Visitors\n\nVisitors use the marked bays near the entrance.\n"
        )
    (corpus / "berlin" / "cleaning.md").write_text(
        "# Cleaning agreement\n\n## Services\n\nThe supplier agrees to clean the office every weekday evening.\n"
    )
    registry.provider.script = describing
    with TestClient(create_app(settings, providers=registry, in_process_worker=True)) as client:  # type: ignore[arg-type]
        yield client


def ready(client: TestClient, corpus: Path, **config: Any) -> str:
    kb = create_kb(client, corpus, cache={"enabled": False}, **config)
    assert build(client, kb["id"])["status"] == "completed"
    return str(kb["id"])


def files(events: list[dict[str, Any]]) -> set[str]:
    return {s["document_uri"] for e in events if e["type"] == "sources" for s in e["sources"]}


PERMIT_Q = "What does a parking permit cost per month?"


def test_a_question_limited_to_a_folder_only_uses_that_folder(client: TestClient, corpus: Path) -> None:
    kb = ready(client, corpus)
    assert files(chat(client, kb, PERMIT_Q)) >= {"berlin/parking-rules.md", "lyon/parking-rules.md"}
    assert files(chat(client, kb, PERMIT_Q, filters={"folder": "lyon"})) == {"lyon/parking-rules.md"}
    # A folder that doesn't exist, or that starts with the same letters, finds nothing rather than everything.
    for folder in ("lyo", "nowhere"):
        events = chat(client, kb, PERMIT_Q, filters={"folder": folder})
        assert files(events) == set() and events[-1]["outcome"] == "abstained"


def test_described_documents_have_a_kind_to_pick_and_a_summary_to_find(client: TestClient, corpus: Path) -> None:
    kb = ready(client, corpus, enrichment={"documents": True})
    assert client.get(f"/api/kbs/{kb}/choices").json() == {
        "folders": ["berlin", "lyon"],
        "kinds": ["Contract", "Policy"],
    }
    reports = {d["uri"]: d["report"] for d in client.get(f"/api/kbs/{kb}/documents").json()}
    assert reports["berlin/cleaning.md"]["kind"] == "Contract"
    assert reports["lyon/parking-rules.md"]["summary"] == SUMMARY

    events = chat(client, kb, "How do staff book parking and who approves it?")
    source = next(e for e in events if e["type"] == "sources")["sources"][0]
    assert source["section"] == "Summary written by Archie" and SUMMARY in source["preview"]
    policies = files(chat(client, kb, "How often is the office cleaned?", filters={"kind": "Policy"}))
    assert "berlin/cleaning.md" not in policies

    # It is not one of the document's own passages: not listed, not offered as a question.
    listed = client.get(f"/api/kbs/{kb}/documents/chunks", params={"uri": "lyon/parking-rules.md"}).json()["chunks"]
    assert listed and all(SUMMARY not in chunk["text"] for chunk in listed)
    assert not any("archie" in question.lower() for question in client.get(f"/api/kbs/{kb}/suggestions").json())


def test_a_summary_never_repeats_a_passage_the_owner_took_out(
    client: TestClient, corpus: Path, registry: FakeRegistry
) -> None:
    path = corpus / "lyon" / "parking-rules.md"
    path.write_text(path.read_text() + "They sign in at the desk and return the badge when they leave. " * 12)
    kb = ready(client, corpus, enrichment={"documents": True}, chunking={"chunk_size": 100, "overlap_pct": 0})
    question, uri = "How do staff book parking and who approves it?", "lyon/parking-rules.md"

    def summarised() -> bool:
        events = chat(client, kb, question, filters={"folder": "lyon"})
        return any(SUMMARY in s["preview"] for e in events if e["type"] == "sources" for s in e["sources"])

    assert summarised()
    chunks = f"/api/kbs/{kb}/documents/chunks"
    permits = next(c for c in client.get(chunks, params={"uri": uri}).json()["chunks"] if "permit" in c["text"])
    where = {"uri": uri, "ordinal": permits["ordinal"]}
    assert client.patch(chunks, json={**where, "excluded": True}).status_code == 200
    assert not summarised()
    assert client.delete(chunks, params=where).status_code == 204
    assert summarised()

    # Read again with the passage still out, the model is not shown it.
    assert client.patch(chunks, json={**where, "excluded": True}).status_code == 200
    registry.provider.chat_calls.clear()
    config = client.get(f"/api/kbs/{kb}").json()["config"]
    config["enrichment"]["document_tokens"] = 2900  # every document is read again
    assert client.post(f"/api/kbs/{kb}/configs", json={"config": config}).status_code == 201
    assert build(client, kb)["status"] == "completed"
    asked = [c[-1]["content"] for c in registry.provider.chat_calls if "Parking in Lyon" in c[-1]["content"]]
    assert asked and all("forty euros" not in prompt for prompt in asked)


def test_a_failed_description_leaves_the_document_searchable(
    client: TestClient, corpus: Path, registry: FakeRegistry
) -> None:
    registry.provider.script = lambda messages: "I cannot do that."
    kb = ready(client, corpus, enrichment={"documents": True})
    registry.provider.script = describing
    assert "lyon/parking-rules.md" in files(chat(client, kb, PERMIT_Q))
    assert client.get(f"/api/kbs/{kb}/choices").json()["kinds"] == []


def test_a_named_document_is_searched_first_and_everything_if_that_fails(client: TestClient, corpus: Path) -> None:
    kb = ready(client, corpus)
    assert files(chat(client, kb, "What does Parking in Lyon say about a permit per month?")) == {
        "lyon/parking-rules.md"
    }
    # The named document has nothing on cleaning, so the answer still comes from the one that does.
    events = chat(client, kb, "Does Parking in Lyon say the supplier agrees to clean the office every weekday evening?")
    assert "berlin/cleaning.md" in files(events) and events[-1]["outcome"] == "answered"


def test_only_pointing_at_a_document_names_it() -> None:
    reports = [
        {"uri": "refund-policy.md", "report": {"title": "Refund policy"}},
        {"uri": "hr/leave.pdf", "report": {"title": "Leave"}},
        {"uri": "shoes.md", "report": {"title": "Shoes"}},
    ]

    def names(question: str, hidden: Hidden = NOTHING) -> list[str]:
        return named(question, reports, hidden) if may_name_document(question) else []

    assert names("What does the refund policy say about shoes?") == ["refund-policy.md"]
    assert names("According to the Refund Policy, who pays shipping?") == ["refund-policy.md"]
    assert names("Was steht in leave.pdf über Urlaub?") == ["hr/leave.pdf"]
    assert names("What is the refund policy for shoes?") == []
    assert names("How much leave do I get in shoes?") == []  # one common word is not a name
    assert names("What does maternity-leave.pdf say?") == []
    assert names("What is in leave.pdf?", Hidden(("hr",))) == []


def test_leaving_descriptions_off_keeps_existing_indexes_valid() -> None:
    config = KnowledgeBaseConfig()
    # What release 0.1.0 computed for these settings: any other value asks everyone to rebuild after an upgrade.
    assert config.index_fingerprint() == "5269f84450a5210576beeb2696ab95a7b475aff13e59c4d9e55834640579548b"
    config.enrichment.documents = True
    assert config.index_fingerprint() != KnowledgeBaseConfig().index_fingerprint()
