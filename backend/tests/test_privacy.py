from __future__ import annotations

import csv
import io
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from ragkit.accounts import required_role
from ragkit.agent import Agent, ChatRequest
from ragkit.api import create_app
from ragkit.cache import AnswerCache
from ragkit.jobs import purge_traces
from ragkit.privacy import DETECTORS, Redactor, redact
from ragkit.settings import Settings
from ragkit.telemetry import Trace
from tests.conftest import FakeRegistry
from tests.test_build import World

ALL = list(DETECTORS)


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("mail me at jane.doe+rag@example.co.uk now", "EMAIL"),
        ("call +1 (555) 123-4567 today", "PHONE"),
        ("call 555-123-4567 today", "PHONE"),
        ("office 020 7946 0958 ext", "PHONE"),
        ("mobile 0300-1234567 ok", "PHONE"),
        ("card 4111 1111 1111 1111 expires", "CARD"),
        ("card 4111-1111-1111-1111 expires", "CARD"),
        ("iban GB82 WEST 1234 5698 7654 32 please", "IBAN"),
        ("server 192.168.10.4 is down", "IP"),
        ("ssn 123-45-6789 on file", "NATIONAL_ID"),
        ("cnic 12345-1234567-1 on file", "NATIONAL_ID"),
    ],
)
def test_detects_personal_data(text: str, kind: str) -> None:
    assert f"[REDACTED_{kind}_1]" in redact(text, ALL)


@pytest.mark.parametrize(
    "text",
    [
        "ISBN 978-0-671-02703-2 is the 1936 edition",
        "Published in 1936, 1964, 1981 and 1998",
        "card 4111 1111 1111 1112 fails the Luhn check",
        "iban GB00 WEST 1234 5698 7654 32 has a bad checksum",
        "version 999.1.1.1 is not an address",
        "see pages 12-14 and chapter 4567",
        "the 2-for-1 deal on 3 items",
        "order 1234 5698 7654 32 shipped",
    ],
)
def test_ignores_lookalikes(text: str) -> None:
    assert redact(text, ALL) == text


def test_placeholders_are_consistent_per_value() -> None:
    redactor = Redactor(ALL)
    first = redactor.redact("a@x.io wrote to b@y.io")
    second = redactor.redact("reply to a@x.io")
    assert first == "[REDACTED_EMAIL_1] wrote to [REDACTED_EMAIL_2]"
    assert second == "reply to [REDACTED_EMAIL_1]"


def test_only_selected_kinds_are_redacted() -> None:
    assert redact("a@x.io 192.168.0.1", ["ip"]) == "a@x.io [REDACTED_IP_1]"


def test_overlapping_matches_prefer_higher_priority_kind() -> None:
    text = "iban GB82 WEST 1234 5698 7654 32"
    assert redact(text, ALL) == "iban [REDACTED_IBAN_1]"


def test_empty_and_clean_text() -> None:
    assert redact("", ALL) == ""
    assert redact("nothing personal here", ALL) == "nothing personal here"


# What Archie keeps of the questions people ask

PERSON = "maria.lopez@example.com"
PRIVATE_Q = f"What ratio of browns to greens should {PERSON} use in a compost pile?"
PLAIN_Q = "What ratio of browns to greens should a compost pile have?"


async def _asked(
    settings: Settings, registry: FakeRegistry, corpus: Path, spy: list[Trace], **telemetry: Any
) -> tuple[World, str, Agent]:
    world = World(settings, registry)
    kb_id = world.create(corpus, telemetry=telemetry, agent={"confidence_threshold": 0.0})
    assert (await world.build(kb_id))["status"] == "completed"
    agent = Agent(world.db, world.index, registry, AnswerCache(world.db), observer=spy.append)  # type: ignore[arg-type]
    for question in (PRIVATE_Q, PLAIN_Q, PLAIN_Q):
        events = [event async for event in agent.run(kb_id, ChatRequest(question, session_id="visitor-7"))]
        assert events[-1]["type"] == "done"
    return world, kb_id, agent


def _everything(world: World, *tables: str) -> str:
    return "".join(str(world.db._all(f"SELECT * FROM {table}")) for table in tables)


async def test_personal_data_in_a_question_is_not_kept(settings: Any, registry: Any, corpus: Path) -> None:
    sent: list[Trace] = []  # what an observability tool would get
    world, kb_id, _ = await _asked(settings, registry, corpus, sent, level="verbose")
    kept = _everything(world, "traces", "answer_cache")
    assert PERSON not in kept + str(sent) and PLAIN_Q in kept
    questions = [row["query"] for row in world.db.asked_questions(kb_id)]
    assert questions[0].startswith("What ratio of browns to greens should [") and questions[1:] == [PLAIN_Q] * 2
    assert [row["outcome"] for row in world.db.asked_questions(kb_id)][2] == "cache_hit"  # plain ones are still reused


async def test_questions_can_be_kept_word_for_word(settings: Any, registry: Any, corpus: Path) -> None:
    world, kb_id, _ = await _asked(settings, registry, corpus, [], questions="full")
    assert world.db.asked_questions(kb_id)[0]["query"] == PRIVATE_Q


async def test_with_questions_off_only_numbers_remain(settings: Any, registry: Any, corpus: Path) -> None:
    sent: list[Trace] = []
    world, kb_id, _ = await _asked(settings, registry, corpus, sent, questions="off", level="verbose")
    kept = _everything(world, "traces", "answer_cache", "conversation_turns")
    assert "browns to greens should" not in kept + str(sent) and "visitor-7" not in kept + str(sent)
    rows = world.db.asked_questions(kb_id)
    assert [row["outcome"] for row in rows] == ["answered"] * 3 and all(row["total_ms"] > 0 for row in rows)
    assert world.db.gap_rows(0) == []


async def test_minimal_records_leave_no_question_in_the_cache(settings: Any, registry: Any, corpus: Path) -> None:
    world, _, _ = await _asked(settings, registry, corpus, [], level="minimal")
    assert world.db._all("SELECT * FROM traces") == [] == world.db._all("SELECT * FROM answer_cache")


def test_a_query_written_from_the_question_is_cleaned_too() -> None:
    def trace() -> Trace:
        made = Trace("kb", 1, f"orders of {PERSON}")
        with made.span("calculate") as attributes:
            attributes |= {"query": f"SELECT * FROM t WHERE email = '{PERSON}'", "rows": 3}
        made.error = {"stage": "calculate", "type": "X", "message": f"no column {PERSON}"}
        return made

    redacted, forgotten = trace(), trace()
    redacted.redact(Redactor(["email"]).redact)
    forgotten.forget_question()
    assert PERSON not in str(redacted.to_record()) and "SELECT * FROM t" in str(redacted.to_record())
    assert "SELECT" not in str(forgotten.to_record()) and PERSON not in str(forgotten.to_record())
    assert forgotten.spans[0]["attributes"] == {"rows": 3}


async def test_old_answers_expire_with_the_activity(settings: Any, registry: Any, corpus: Path) -> None:
    world, kb_id, _ = await _asked(settings, registry, corpus, [], retention_days=7)
    world.db._run("UPDATE answer_cache SET last_asked_at = last_asked_at - ?", (6 * 86400,))
    purge_traces(world.db)
    assert PLAIN_Q in _everything(world, "answer_cache")
    world.db._run("UPDATE answer_cache SET last_asked_at = last_asked_at - ?", (2 * 86400,))
    purge_traces(world.db)
    assert _everything(world, "answer_cache") == "[]" and len(world.db.asked_questions(kb_id)) == 3


def test_export_and_erase(settings: Settings, registry: FakeRegistry, corpus: Path) -> None:
    app = create_app(settings, providers=registry)  # type: ignore[arg-type]
    with TestClient(app) as client:
        made = [
            client.post("/api/kbs", json={"name": name, "config": {"source": {"type": "uploads"}}}).json()["id"]
            for name in ("Café 人事", "Other")
        ]
        db = app.state.context.db
        for kb_id in made:
            for question in ("=HYPERLINK(1)", 'Is "a, b" right?'):
                db.insert_trace(Trace(kb_id, 1, question, outcome="answered").to_record())
            db.add_turn(f"{kb_id}:s", "q", "a", 5)
            db.cache_record(f"{kb_id}:i:q", "q", "q", None, "a", [], 10)

        export = client.get(f"/api/kbs/{made[0]}/questions.csv")
        assert "Caf%C3%A9%20%E4%BA%BA%E4%BA%8B" in export.headers["content-disposition"]
        rows = list(csv.reader(io.StringIO(export.content.decode("utf-8-sig"))))
        assert [row[1] for row in rows] == ["Question", "'=HYPERLINK(1)", 'Is "a, b" right?']

        assert client.delete(f"/api/kbs/{made[0]}/questions").status_code == 204
        left = str([db._all(f"SELECT * FROM {t}") for t in ("traces", "answer_cache", "conversation_turns")])
        assert made[0] not in left and left.count(made[1]) == 4
    assert required_role("DELETE", "/api/kbs/kb_1/questions") == "owner"
    assert required_role("GET", "/api/kbs/kb_1/questions.csv") == "editor"
