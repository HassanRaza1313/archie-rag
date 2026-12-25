"""Per-document permissions (C3): whoever may not see a folder can't get at it by any route."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from ragkit.access import MANAGER, STRANGER, Hidden, Reader, folder_choices, inside
from ragkit.accounts import required_role
from ragkit.agent import Agent, ChatRequest
from ragkit.api import create_app
from ragkit.settings import Settings
from tests.conftest import FakeRegistry
from tests.pdf_factory import PdfPage, write_pdf
from tests.test_api import build, chat, create_kb
from tests.test_tables import script

SECRET = "Zanzibar"  # only ever written in the limited folder
Q = "What is the codename of the merger project?"
TOTAL_Q = "What was the total salary over all staff?"


@dataclass
class Office:
    owner: TestClient
    kb: str
    people: dict[str, tuple[str, TestClient]]  # name: (user id, their browser)
    registry: FakeRegistry

    def limit(self, *names: str, folder: str = "hr") -> None:
        rules = [{"folder": folder, "people": [self.people[name][0] for name in names]}]
        response = self.owner.put(f"/api/kbs/{self.kb}/access", json={"rules": rules})
        assert response.status_code == 200, response.text

    def browser(self, name: str) -> TestClient:
        return self.people[name][1]


@pytest.fixture
def office(settings: Settings, registry: FakeRegistry, corpus: Path) -> Iterator[Office]:
    (corpus / "hr").mkdir()
    (corpus / "hr" / "merger.md").write_text(
        f"# Merger project\n\n## Codename {SECRET}\n\nThe codename of the merger project is {SECRET}. "
        f"The merger project closes in May, and {SECRET} stays confidential until then.\n"
    )
    (corpus / "hr" / "pay.csv").write_text("Staff,Salary\nAnn,1000\nBob,2500\n")
    page = PdfPage().text(72, 700, 11, f"The merger project timetable names {SECRET} as its working codename.")
    write_pdf(corpus / "hr" / "plan.pdf", [page], title="Plan")
    (corpus / "hr-news.md").write_text(
        "# Merger news\n\nThe merger project was announced; its codename is not public.\n"
    )
    registry.provider.script = script({})
    with TestClient(create_app(settings, providers=registry, in_process_worker=True)) as owner:  # type: ignore[arg-type]
        made = {"email": "own@example.com", "name": "O", "password": "long enough pw"}
        assert owner.post("/api/auth/owner", json=made).status_code == 201
        kb = create_kb(owner, corpus, agent={"confidence_threshold": 0.0, "verification": "off"})["id"]
        assert build(owner, kb)["status"] == "completed"
        people = {}
        for name, role in (("ann", "viewer"), ("bob", "viewer"), ("eve", "editor")):
            invited = owner.post("/api/users", json={"email": f"{name}@example.com", "role": role}).json()
            browser = TestClient(owner.app)
            joined = browser.post(f"/api/auth/invite/{invited['invite_token']}", json={"password": "long enough pw"})
            assert joined.status_code == 200
            people[name] = (invited["user"]["id"], browser)
        yield Office(owner, kb, people, registry)


def told(browser: TestClient, kb: str, question: str = Q, **body: Any) -> str:
    """Everything a person receives for a question: the answer, its sources and the closest passages."""
    return str(chat(browser, kb, question, **body))


def test_only_the_people_named_get_answers_from_a_limited_folder(office: Office) -> None:
    kb, ann, bob = office.kb, office.browser("ann"), office.browser("bob")
    assert SECRET in told(bob, kb)  # nothing is limited yet
    office.limit("ann")
    assert SECRET in told(ann, kb) and SECRET in told(office.browser("eve"), kb) and SECRET in told(office.owner, kb)
    # Asked after everyone else, so an answer kept for them would show here.
    reply = told(bob, kb)
    assert SECRET not in reply and "hr/" not in reply and "hr-news.md" in reply
    assert SECRET not in told(bob, kb, "Codename Zanzibar?".replace(SECRET, "of the merger"))
    assert SECRET not in told(bob, kb, filters={"file_name": "merger.md"})  # the retry drops filters, never this
    office.limit("ann", "bob")
    assert SECRET in told(bob, kb)


def test_totals_leave_out_a_limited_sheet(office: Office) -> None:
    prompts: list[str] = []
    reply = script({"You turn questions": "SELECT SUM(salary) AS total FROM pay"})

    def recorded(messages: list[dict[str, str]]) -> str:
        prompts.append(messages[-1]["content"])
        return str(reply(messages))

    office.registry.provider.script = recorded
    office.limit("ann")
    assert "3500" in told(office.browser("ann"), office.kb, TOTAL_Q)
    assert any("pay.csv" in prompt for prompt in prompts)
    prompts.clear()
    assert "3500" not in told(office.browser("bob"), office.kb, TOTAL_Q)
    assert prompts and not any("pay" in prompt for prompt in prompts)  # the model isn't told the sheet exists


def test_share_links_and_ask_keys_never_see_a_limited_folder(office: Office) -> None:
    office.limit("ann", "bob")
    token = office.owner.post(f"/api/kbs/{office.kb}/share", json={"enabled": True}).json()["share_token"]
    visitor = TestClient(office.owner.app)
    shared = visitor.post(f"/api/share/{token}/chat", json={"query": Q})
    assert shared.status_code == 200 and SECRET not in shared.text and "hr-news.md" in shared.text
    assert SECRET.lower() not in visitor.get(f"/api/share/{token}/suggestions").text.lower()

    for scope, sees in (("ask", False), ("manage", True)):
        key = office.owner.post("/api/keys", json={"name": scope, "kb_id": office.kb, "scope": scope}).json()["token"]
        headers = {"Authorization": f"Bearer {key}"}
        body = {"model": office.kb, "messages": [{"role": "user", "content": Q}]}
        reply = visitor.post("/v1/chat/completions", json=body, headers=headers)
        assert reply.status_code == 200 and (SECRET in reply.text) is sees


def test_page_images_and_suggested_questions_follow_the_rules(office: Office) -> None:
    context = office.owner.app.state.context  # type: ignore[attr-defined]
    collection = context.db.get_kb(office.kb)["active_collection"]
    passage = context.index.document_chunks(collection, "hr/plan.pdf")[0]["id"]
    office.limit("ann")
    url = f"/api/kbs/{office.kb}/passages/{passage}/page"
    assert office.browser("ann").get(url).status_code == 200
    assert office.browser("bob").get(url).status_code == 404
    context.index.sample_payloads = lambda *_: context.index.document_chunks(collection, "hr/merger.md")
    suggested = f"/api/kbs/{office.kb}/suggestions"
    assert SECRET.lower() in office.browser("ann").get(suggested).text.lower()
    assert office.browser("bob").get(suggested).json() == []


async def test_a_group_brings_its_own_rules(office: Office, corpus: Path) -> None:
    office.limit("ann")
    front = {
        "source": {"type": "uploads"},
        "retrieval": {"groups": [office.kb]},
        "agent": {"confidence_threshold": 0.0},
    }
    asking = office.owner.post("/api/kbs", json={"name": "front desk", "config": front}).json()["id"]
    assert SECRET in told(office.browser("ann"), asking) and SECRET not in told(office.browser("bob"), asking)


async def test_a_document_indexed_a_moment_ago_is_already_hidden(office: Office) -> None:
    """The list of known documents can lag behind a running build; the rule itself can't."""
    office.limit("ann")
    context = office.owner.app.state.context  # type: ignore[attr-defined]
    context.db._run("DELETE FROM indexed_documents WHERE uri LIKE ?", ("hr/%",))
    agent: Agent = context.agent
    assert SECRET not in str(await agent.search(office.kb, Q, STRANGER)) + str(await agent.search(office.kb, Q))
    assert SECRET in str(await agent.search(office.kb, Q, MANAGER))
    events = [event async for event in agent.run(office.kb, ChatRequest(Q))]  # no reader named: a stranger
    assert SECRET not in str(events)


def test_only_owners_set_rules_and_mistakes_are_refused(office: Office) -> None:
    url = f"/api/kbs/{office.kb}/access"
    assert required_role("GET", url) == required_role("PUT", url) == "owner"
    assert office.browser("eve").put(url, json={"rules": []}).status_code == 403
    for rules in (
        [{"folder": "hr", "people": ["usr_gone"]}],
        [{"folder": "hr", "people": []}, {"folder": "hr/", "people": []}],
        [{"folder": "/", "people": []}],
    ):
        assert office.owner.put(url, json={"rules": rules}).status_code == 422
    saved = office.owner.put(url, json={"rules": [{"folder": "hr/", "people": []}, {"folder": "old", "people": []}]})
    assert [(rule["folder"], rule["documents"]) for rule in saved.json()["rules"]] == [("hr", 3), ("old", 0)]
    assert saved.json()["folders"] == ["hr"]


def test_what_counts_as_inside() -> None:
    assert inside("hr/pay.pdf", "hr") and inside("hr", "hr") and inside("https://x.io/a/b", "https://x.io/a")
    assert not inside("hr-news.md", "hr") and not inside("a/hr/x", "hr")
    assert Hidden(("hr",)).covers(None) and not Hidden().covers(None)  # an unknown origin is hidden once rules exist
    assert not Reader().sees_all
    assert folder_choices(["a/b/c.md", "top.md", "https://x.io/docs/p"]) == [
        "a",
        "a/b",
        "https://x.io",
        "https://x.io/docs",
    ]
