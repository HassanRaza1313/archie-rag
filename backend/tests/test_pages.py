"""Showing a source in its document (G4) and dating it (G5)."""

from __future__ import annotations

import asyncio
import io
import os
import zipfile
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from ragkit import pages
from ragkit.agent import NEWER_WINS, format_sources, old_before, source_label
from ragkit.api import create_app
from ragkit.config import KnowledgeBaseConfig
from ragkit.pages import PageError, PageRenderer, document_date, embedded_date, matched_words, render
from ragkit.parsing import ParsedDocument
from ragkit.retrieval import Candidate
from ragkit.settings import Settings
from ragkit.sources import DocumentRef
from tests.conftest import FakeRegistry
from tests.pdf_factory import PdfPage, write_pdf
from tests.test_api import build, chat, create_kb

REFUND = "Refunds are paid within fourteen days of the return arriving at our warehouse."
SHIPPING = "Standard shipping takes three working days and costs four euros per parcel."


def policy(path: Path) -> Path:
    first = PdfPage().text(72, 720, 18, "Store policy", bold=True).text(72, 600, 11, SHIPPING).text(72, 300, 11, REFUND)
    return write_pdf(path, [first, PdfPage().text(72, 700, 11, "Contact us by post or by phone on weekdays.")])


def yellow_rows(image: bytes) -> tuple[float, float]:
    """The highlighted band, as fractions of the page height from the top."""
    picture = Image.open(io.BytesIO(image)).convert("RGB")
    rows = [
        y
        for y in range(picture.height)
        if any(p[0] > 200 and p[1] > 150 and p[2] < 90 for p in (picture.getpixel((x, y)) for x in range(100, 900, 7)))  # type: ignore[index]
    ]
    return rows[0] / picture.height, rows[-1] / picture.height


def test_marks_the_passage_where_it_stands_on_the_page(tmp_path: Path) -> None:
    path = policy(tmp_path / "policy.pdf")
    image, marked = render(str(path), 1, REFUND)
    top, bottom = yellow_rows(image)
    assert marked and 0.59 < top < bottom < 0.64  # baseline 300 of 792 points: 62% down, and nothing else marked
    image, marked = render(str(path), 1, "# Shipping\n" + SHIPPING.replace("three working", "three  working"))
    top, bottom = yellow_rows(image)
    assert marked and 0.21 < top < bottom < 0.26


def test_a_page_without_the_passage_is_shown_unmarked(tmp_path: Path) -> None:
    image, marked = render(str(policy(tmp_path / "policy.pdf")), 2, REFUND)
    assert not marked and Image.open(io.BytesIO(image)).height == pages.MAX_PIXELS


def test_common_words_alone_are_not_marked() -> None:
    page = ["the", "cat", "sat", "on", "the", "mat", "and", "the", "dog", "of", "the", "house"]
    assert matched_words(page, ["the", "price", "of", "the", "thing"]) == []
    assert matched_words(page, ["says", "the", "dog", "of", "the", "house", "today"]) == [7, 8, 9, 10, 11]


def test_a_page_that_hangs_is_stopped_and_the_next_one_still_works(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = policy(tmp_path / "policy.pdf")

    async def scenario() -> None:
        renderer = PageRenderer()
        try:
            monkeypatch.setattr(pages, "RENDER_TIMEOUT_S", 0.001)
            with pytest.raises(PageError):
                await renderer.draw(path, 1, REFUND)
            monkeypatch.setattr(pages, "RENDER_TIMEOUT_S", 60)
            assert (await renderer.draw(path, 1, REFUND))[1]
            (tmp_path / "broken.pdf").write_bytes(b"%PDF-1.4 nonsense")
            with pytest.raises(PageError):
                await renderer.draw(tmp_path / "broken.pdf", 1, REFUND)
        finally:
            renderer.close()

    asyncio.run(scenario())


def test_api_serves_only_the_passages_own_pages(settings: Settings, registry: FakeRegistry, corpus: Path) -> None:
    path = policy(corpus / "policy.pdf")
    with TestClient(create_app(settings, providers=registry, in_process_worker=True)) as client:  # type: ignore[arg-type]
        kb = create_kb(client, corpus)
        assert build(client, kb["id"])["status"] == "completed"
        done = chat(client, kb["id"], "When are refunds paid after a return arriving at the warehouse?")[-1]
        source = next(s for s in done["citations"] if s["file"] == "policy.pdf")
        url = f"/api/kbs/{kb['id']}/passages/{source['chunk_id']}/page"

        shown = client.get(url)
        assert shown.status_code == 200 and shown.headers["content-type"] == "image/png"
        assert shown.headers["x-passage-marked"] == "true"
        assert client.get(url, params={"page": 9}).status_code == 404
        assert client.get(url.replace(source["chunk_id"], "../../x")).status_code in (404, 422)

        guide = next(
            c
            for c in client.get(
                f"/api/kbs/{kb['id']}/documents/chunks", params={"uri": "home-composting-guide.md"}
            ).json()["chunks"]
        )
        assert client.get(f"/api/kbs/{kb['id']}/passages/{guide['id']}/page").status_code == 415

        front = create_kb(client, corpus, name="front", retrieval={"groups": [kb["id"]]})
        via_front = client.get(f"/api/kbs/{front['id']}/passages/{source['chunk_id']}/page")
        assert via_front.status_code == 200  # a chatbot may show what the chatbots it searches answered from
        other = create_kb(client, corpus, name="other")
        assert client.get(f"/api/kbs/{other['id']}/passages/{source['chunk_id']}/page").status_code == 404

        write_pdf(path, [PdfPage().text(72, 700, 11, "Rewritten since.")])
        changed = client.get(url)
        assert changed.status_code == 404 and "changed" in changed.json()["detail"]
        path.unlink()
        assert client.get(url).status_code == 404


def test_date_comes_from_the_service_then_the_file_then_the_file_system(tmp_path: Path) -> None:
    path = tmp_path / "a.md"
    path.write_text("x")
    os.utime(path, (1_600_000_000, 1_600_000_000))  # 2020-09-13

    def dated(ref: DocumentRef, embedded: str | None = None) -> str | None:
        return document_date(ref, ParsedDocument("t", [], date=embedded))

    assert dated(DocumentRef("https://x/1", path, 1, {"updated": "2024-05-06T10:00:00.000+0000"}), "2019-01-01") == (
        "2024-05-06"
    )
    assert dated(DocumentRef("a.md", path, 1), "2019-01-01") == "2019-01-01"
    assert dated(DocumentRef("a.md", path, 1)) == "2020-09-13"
    assert dated(DocumentRef("a.md", path, 1, dated_by_copy=True)) is None  # uploaded: the file time says nothing
    assert dated(DocumentRef("https://x/1", path, 1)) is None  # downloaded: likewise
    assert dated(DocumentRef("https://x/1", path, 1, {"updated": "yesterday"})) is None


def test_dates_inside_files(tmp_path: Path) -> None:
    core = (
        '<cp:coreProperties xmlns:cp="c" xmlns:dcterms="d"><dcterms:created>2001-01-01T00:00:00Z</dcterms:created>'
        "<dcterms:modified>2022-03-04T05:06:07Z</dcterms:modified></cp:coreProperties>"
    )
    with zipfile.ZipFile(tmp_path / "a.docx", "w") as archive:
        archive.writestr("docProps/core.xml", core)
    assert embedded_date(tmp_path / "a.docx") == "2022-03-04"
    with zipfile.ZipFile(tmp_path / "future.docx", "w") as archive:
        archive.writestr("docProps/core.xml", core.replace("2022", "2922"))
    assert embedded_date(tmp_path / "future.docx") is None
    pdf = write_pdf(tmp_path / "a.pdf", [PdfPage().text(72, 700, 11, "Hello")], title="T")
    pdf.write_bytes(pdf.read_bytes().replace(b"/Title (T)", b"/ModDate (D:20210203040506+01'00')"))
    assert embedded_date(pdf) == "2021-02-03"
    (tmp_path / "broken.pdf").write_bytes(b"nope")
    assert embedded_date(tmp_path / "broken.pdf") is None


def _candidate(name: str, date: str | None) -> Candidate:
    payload: dict[str, Any] = {"file_name": name, "text": "Text.", "document_date": date}
    return Candidate(id=name, payload=payload, text="Text.")


def test_model_is_told_dates_and_that_newer_wins_only_when_dates_differ() -> None:
    old, new, undated = _candidate("old.pdf", "2019-01-01"), _candidate("new.pdf", "2025-01-01"), _candidate("x", None)
    prompt = format_sources([old, new], None)
    assert "old.pdf, last changed 2019-01-01" in prompt and prompt.endswith(NEWER_WINS)
    assert NEWER_WINS not in format_sources([old, undated], None)
    assert NEWER_WINS not in format_sources([old, old], None)


def test_old_sources_are_marked_unless_the_chatbot_opts_out() -> None:
    def marked(months: int, date: str | None) -> bool:
        config = KnowledgeBaseConfig.model_validate({"context": {"old_after_months": months}})
        return bool(source_label(1, _candidate("a", date), old_before(config))["old"])

    assert marked(24, "2019-01-01") and not marked(24, "2026-06-01")
    assert not marked(0, "2019-01-01") and not marked(24, None)
