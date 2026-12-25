"""A found passage that names another document brings that document's best passage too (F6)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from ragkit.access import NOTHING, Hidden
from ragkit.api import create_app
from ragkit.scope import referred
from ragkit.settings import Settings
from tests.conftest import FakeRegistry
from tests.test_api import build, chat, create_kb

BADGE_Q = "What happens when I lose my office badge?"
BADGE = "When you lose your office badge, that counts as a security event. Follow the incident procedure the same day."


@pytest.fixture
def client(settings: Settings, registry: FakeRegistry, corpus: Path) -> Iterator[TestClient]:
    for path in corpus.glob("*"):
        path.unlink()
    (corpus / "badges.md").write_text(f"# Badge handbook\n\n{BADGE}\n")
    (corpus / "security").mkdir()
    (corpus / "security" / "incident-procedure.html").write_text(
        "<html><body><h1>Incident procedure</h1><p>Call extension 4410 at once.</p></body></html>"
    )
    (corpus / "canteen.md").write_text("# Canteen menu\n\nSoup is served daily from noon.\n")
    with TestClient(create_app(settings, providers=registry, in_process_worker=True)) as client:  # type: ignore[arg-type]
        yield client


def read(client: TestClient, corpus: Path, question: str = BADGE_Q, ask: Any = None, **context: Any) -> list[str]:
    kb = create_kb(client, corpus, cache={"enabled": False}, context=context)["id"]
    assert build(client, kb)["status"] == "completed"
    events = chat(client, kb, question, **(ask or {}))
    return [s["document_uri"] for e in events if e["type"] == "sources" for s in e["sources"]]


def test_the_document_a_passage_refers_to_is_read_too(client: TestClient, corpus: Path) -> None:
    assert read(client, corpus) == ["badges.md", "security/incident-procedure.html"]
    trace = client.get("/api/traces").json()[0]
    detail = client.get(f"/api/traces/{trace['id']}").json()
    assert "references" in [span["name"] for span in detail["data"]["spans"]]  # Activity shows where the time went


def test_the_owner_can_switch_it_off(client: TestClient, corpus: Path) -> None:
    assert read(client, corpus, follow_references=False) == ["badges.md"]


@pytest.mark.parametrize("filters", [{"file_type": "md"}, {"document_uri": ["badges.md", "canteen.md"]}])
def test_a_reference_never_leaves_what_the_person_limited_the_question_to(
    client: TestClient, corpus: Path, filters: dict[str, Any]
) -> None:
    assert read(client, corpus, ask={"filters": filters}) == ["badges.md"]


def test_what_counts_as_a_reference() -> None:
    reports = [
        {"uri": "a/incident-procedure.pdf", "report": {"title": "What to do in an incident"}},
        {"uri": "travel.md", "report": {"title": "Travel"}},
        {"uri": "s3://bucket/hr/leave_rules.docx", "report": {}},
    ]

    def uris(text: str, hidden: Hidden = NOTHING) -> list[str]:
        return [uri for uri, _ in referred(text, reports, hidden)]

    assert referred("Stay calm. Follow the Incident Procedure today. Then rest.", reports, NOTHING) == [
        ("a/incident-procedure.pdf", "Follow the Incident Procedure today.")
    ]
    assert uris("See “What to do in an incident”.") == ["a/incident-procedure.pdf"]
    assert uris("Your travel is paid.") == []  # one common word is not a reference, a file name is
    assert uris("Your trip is paid, see travel.md.") == ["travel.md"]
    assert uris("The leave rules apply.") == ["s3://bucket/hr/leave_rules.docx"]
    assert uris("Incident procedures differ; an incident has a procedure.") == []
    assert uris("Follow the incident procedure.", Hidden(("a",))) == []
