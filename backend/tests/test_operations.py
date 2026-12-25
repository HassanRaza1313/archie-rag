"""Cost per answer (H3), trace export (H4) and the backup taken before an upgrade (H5)."""

from __future__ import annotations

import sqlite3
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from ragkit import otel, storage
from ragkit.api import create_app
from ragkit.config import KnowledgeBaseConfig
from ragkit.settings import Settings
from ragkit.storage import Database
from tests.conftest import FakeRegistry
from tests.test_api import COMPOST_Q, build, chat, create_kb


def test_an_answer_costs_what_its_tokens_cost(settings: Settings, registry: FakeRegistry, corpus: Path) -> None:
    paid = settings.model_copy(update={"openai_api_key": "test-key"})
    with TestClient(create_app(paid, providers=registry, in_process_worker=True)) as client:  # type: ignore[arg-type]
        generation = {"provider": "openai", "model": "big-1"}
        kb = create_kb(client, corpus, generation=generation, cache={"enabled": False})
        local = create_kb(client, corpus, name="local", cache={"enabled": False})
        for one in (kb, local):
            assert build(client, one["id"])["status"] == "completed"
        (listed,) = client.get("/api/prices").json()  # the local model charges nothing, so it isn't asked about
        assert listed["model"] == "big-1" and listed["chatbots"] == ["sample"] and listed["price"] is None

        unpriced = chat(client, kb["id"], COMPOST_Q)[-1]
        assert client.get(f"/api/traces/{unpriced['trace_id']}").json()["cost"] is None
        assert client.get("/api/costs").json()["chatbots"] == []

        price = {"provider": "openai", "model": "big-1", "input": 3, "output": 15}
        assert client.put("/api/prices", json=price | {"output": None}).status_code == 422
        assert client.put("/api/prices", json=price).status_code == 204
        done = chat(client, kb["id"], COMPOST_Q)[-1]
        tokens = done["tokens"]
        trace = client.get(f"/api/traces/{done['trace_id']}").json()
        assert trace["cost"] == pytest.approx((tokens["prompt"] * 3 + tokens["completion"] * 15) / 1e6)

        config = {"source": {"path": str(corpus)}, "generation": generation, "cache": {"enabled": False}}
        judged = client.post(
            f"/api/kbs/{kb['id']}/configs", json={"config": config | {"agent": {"verification": "llm"}}}
        )
        assert judged.is_success, judged.text
        done = chat(client, kb["id"], COMPOST_Q)[-1]
        dearer = client.get(f"/api/traces/{done['trace_id']}").json()
        assert dearer["data"]["helper_tokens"][0] == 100 and dearer["cost"] > trace["cost"]  # the check is paid too

        chat(client, local["id"], COMPOST_Q)
        (row,) = client.get("/api/costs").json()["chatbots"]
        assert row["kb_id"] == kb["id"] and row["questions"] == 2
        assert row["cost"] == pytest.approx(trace["cost"] + dearer["cost"])


@pytest.fixture
def receiver(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[tuple[str, dict[str, str], bytes]]]:
    """A real HTTP endpoint that keeps what an exporter sends."""
    got: list[tuple[str, dict[str, str], bytes]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["content-length"]))
            got.append((self.path, {k.lower(): v for k, v in self.headers.items()}, body))
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_HEADERS", "x-test=1")
    yield got
    server.shutdown()


def test_a_request_reaches_an_opentelemetry_receiver(
    receiver: list[tuple[str, dict[str, str], bytes]], settings: Settings, registry: FakeRegistry, corpus: Path
) -> None:
    from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

    with TestClient(create_app(settings, providers=registry, in_process_worker=True)) as client:  # type: ignore[arg-type]
        kb = create_kb(client, corpus)
        assert build(client, kb["id"])["status"] == "completed"
        done = chat(client, kb["id"], COMPOST_Q + " My mail is ada@example.com")[-1]
    path, headers, body = receiver[0]  # stopping Archie sends what was still queued
    assert path == "/v1/traces" and headers["x-test"] == "1"
    message = ExportTraceServiceRequest.FromString(body)
    spans = {span.name: span for span in message.resource_spans[0].scope_spans[0].spans}
    root, generate = spans["chat"], spans["generate"]
    assert generate.parent_span_id == root.span_id and generate.trace_id == root.trace_id
    assert root.start_time_unix_nano <= generate.start_time_unix_nano < generate.end_time_unix_nano
    assert generate.end_time_unix_nano <= root.end_time_unix_nano
    said = {a.key: a.value for a in root.attributes}
    assert said["archie.request_id"].string_value == done["trace_id"]
    assert "ada@example.com" not in body.decode("latin-1")
    model = {a.key: a.value for a in generate.attributes}
    assert model["gen_ai.usage.input_tokens"].int_value == done["tokens"]["prompt"]


def test_nothing_is_exported_unless_asked(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("OTEL_EXPORTER_OTLP_ENDPOINT", "OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"):
        monkeypatch.setenv(name, "")
    assert otel.exporter() is None


def test_an_upgrade_keeps_the_database_it_found(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path, kept = tmp_path / "ragkit.db", tmp_path / "before-upgrade"
    db = Database(path)
    kb_id = db.create_kb("mine", KnowledgeBaseConfig())
    db.close()
    Database(path).close()
    assert not kept.exists()  # a new install, or the same version again, copies nothing

    old = sqlite3.connect(path)  # as 0.1.0 left it: no version recorded, no cost column
    old.executescript("DROP TABLE meta; ALTER TABLE traces DROP COLUMN cost;")
    old.close()
    monkeypatch.setattr(storage, "__version__", "0.2.1")
    db = Database(path)
    assert db.costs(0) == []  # the upgrade added the column
    db.close()
    (copy,) = kept.glob("*.db")
    assert "0.1.0" in copy.name
    before = sqlite3.connect(copy)
    assert before.execute("SELECT id FROM knowledge_bases").fetchall() == [(kb_id,)]
    assert "cost" not in {row[1] for row in before.execute("PRAGMA table_info(traces)")}
    before.close()

    for version in ("0.3.0", "0.4.0", "0.5.0"):
        monkeypatch.setattr(storage, "__version__", version)
        Database(path).close()
    assert len(list(kept.glob("*.db"))) == 3  # the latest three are enough
