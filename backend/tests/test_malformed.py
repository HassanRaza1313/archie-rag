"""Damaged and hostile files, for every built-in reader (H7).

A reader may refuse a file by raising an error, which the build reports next to its name. It must not crash the
process, hang, or hand on something the rest of the pipeline can't take.
"""

from __future__ import annotations

import random
import time
import zipfile
from collections.abc import Callable
from pathlib import Path

import pytest
from openpyxl import Workbook

from ragkit.chunking import chunk_document
from ragkit.config import ChunkingConfig, ParsingConfig
from ragkit.formats import IMAGE_TYPES, MEDIA_TYPES, READERS
from ragkit.pages import PageError, PageRenderer, embedded_date
from ragkit.parsing import PARSERS, parse_document
from ragkit.tables import read_tables
from tests.pdf_factory import PdfPage, write_pdf

READ = ParsingConfig(ocr="off")  # a page whose text is destroyed would go to OCR, which is slow and not under test
SECONDS = 20  # generous for a slow CI machine; a hang or an exponential blow-up goes far past it


def _pdf(path: Path) -> None:
    write_pdf(path, [PdfPage().text(72, 700, 12, "Refunds take fourteen days."), PdfPage().text(72, 700, 12, "Two")])


def _epub(path: Path) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "META-INF/container.xml",
            '<container xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
            '<rootfile full-path="book.opf"/></rootfiles></container>',
        )
        archive.writestr(
            "book.opf",
            '<package xmlns="http://www.idpf.org/2007/opf"><manifest><item id="a" href="a.xhtml"/></manifest>'
            '<spine><itemref idref="a"/></spine></package>',
        )
        archive.writestr("a.xhtml", "<html><body><h1>One</h1><p>Refunds take fourteen days.</p></body></html>")


def _odf(path: Path) -> None:
    text = "urn:oasis:names:tc:opendocument:xmlns:text:1.0"
    office = "urn:oasis:names:tc:opendocument:xmlns:office:1.0"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr(
            "content.xml",
            f'<o:document-content xmlns:o="{office}" xmlns:t="{text}"><o:body><o:text><t:p>Refunds.</t:p></o:text>'
            "</o:body></o:document-content>",
        )


def _text(content: str) -> Callable[[Path], None]:
    return lambda path: path.write_text(content, encoding="utf-8") and None


MAKERS: dict[str, Callable[[Path], None]] = {
    ".pdf": _pdf,
    ".md": _text("# Refunds\n\nWithin *fourteen* days.\n\n| a | b |\n|---|---|\n| 1 | 2 |\n"),
    ".txt": _text("Refunds take fourteen days.\n" * 5),
    ".html": _text("<html><body><h1>Refunds</h1><table><tr><td>1</td></tr></table><p>Text</p></body></html>"),
    ".csv": _text('City,Revenue\nBerlin,"1,200"\nParis,3\n'),
    ".tsv": _text("City\tRevenue\nBerlin\t12\n"),
    ".json": _text('{"plans": [{"name": "Team", "price": 12}]}'),
    ".eml": _text("From: a@b.c\nSubject: Offer\nContent-Type: text/html\n\n<p>Fourteen days</p>"),
    ".epub": _epub,
    ".odt": _odf,
    ".ods": _odf,
    ".odp": _odf,
}


def damaged(good: bytes, seed: str) -> list[bytes]:
    """The ways files break: cut short, bytes flipped, a piece missing or repeated, or something else entirely."""
    rng = random.Random(seed)
    variants = [b"", b"\x00" * 64, rng.randbytes(2048), good[: len(good) // 2], good[:-20], good[20:]]
    for _ in range(14):
        broken = bytearray(good)
        for _ in range(rng.randint(1, 12)):
            broken[rng.randrange(len(broken))] = rng.randrange(256)
        start = rng.randrange(len(broken))
        piece = broken[start : start + rng.randint(1, 200)]
        variants += [bytes(broken), bytes(broken[:start] + piece * 40 + broken[start:])]
    return variants


def test_every_reader_is_covered() -> None:
    recorded = IMAGE_TYPES | MEDIA_TYPES  # read by OCR and speech models, which decode with Pillow and FFmpeg
    assert (set(READERS) | set(PARSERS)) - recorded == set(MAKERS)


@pytest.mark.parametrize("suffix", sorted(MAKERS))
def test_damaged_files_are_read_or_refused(suffix: str, tmp_path: Path) -> None:
    path = tmp_path / f"file{suffix}"
    MAKERS[suffix](path)
    good = path.read_bytes()
    assert parse_document(path, READ).blocks  # the undamaged file does read
    started = time.monotonic()
    refused = 0
    for content in damaged(good, suffix):
        path.write_bytes(content)
        try:
            document = parse_document(path, READ)
        except Exception as exc:
            assert str(exc) or type(exc).__name__  # what the build report shows
            refused += 1
            continue
        for chunk in chunk_document(document, ChunkingConfig()):
            chunk.text.encode("utf-8")  # storable: a lone surrogate would fail later, in the index
    assert time.monotonic() - started < SECONDS
    if zipfile.is_zipfile(tmp_path / f"file{suffix}") or suffix in (".json", ".pdf"):
        assert refused  # formats with a structure do notice damage


def test_damaged_workbooks_give_no_tables_or_an_error(tmp_path: Path) -> None:
    path = tmp_path / "a.xlsx"
    book = Workbook()
    assert book.active is not None
    book.active.append(["City", "Revenue"])
    book.active.append(["Berlin", 12])
    book.save(path)
    assert read_tables(path)[0]
    good = path.read_bytes()
    started = time.monotonic()
    for content in damaged(good, "xlsx"):
        path.write_bytes(content)
        assert embedded_date(path) is None or len(str(embedded_date(path))) == 10
        try:
            tables, _ = read_tables(path)
        except Exception:
            continue
        assert all(len(row) == len(table.columns) for table in tables for row in table.rows)
    assert time.monotonic() - started < SECONDS


@pytest.mark.parametrize(
    ("name", "content"),
    [
        ("deep.json", b"[" * 100_000 + b"]" * 100_000),
        ("deep.html", b"<div>" * 100_000 + b"text"),
        ("deep.md", b"> " * 50_000 + b"text"),
        ("stars.md", b"*" * 100_000),
        ("brackets.md", b"[" * 100_000),
        ("line.csv", b"a," * 200_000),
        ("quote.csv", b'"' + b"a,b\n" * 100_000),
        ("line.txt", b"word" * 500_000),
    ],
    ids=lambda value: value if isinstance(value, str) else "",  # the content itself is too long for a test's name
)
def test_files_built_to_exhaust_a_reader(name: str, content: bytes, tmp_path: Path) -> None:
    path = tmp_path / name
    path.write_bytes(content)
    started = time.monotonic()
    try:
        chunk_document(parse_document(path, READ), ChunkingConfig())
    except Exception as exc:
        assert isinstance(exc, Exception)
    assert time.monotonic() - started < SECONDS


async def test_a_damaged_pdf_never_breaks_the_page_viewer(tmp_path: Path) -> None:
    path = tmp_path / "a.pdf"
    _pdf(path)
    good = path.read_bytes()
    renderer = PageRenderer()
    try:
        for content in damaged(good, "viewer")[:16]:
            path.write_bytes(content)
            try:
                image, _ = await renderer.draw(path, 1, "Refunds take fourteen days.")
            except PageError:
                continue
            assert image.startswith(b"\x89PNG")
        path.write_bytes(good)
        assert (await renderer.draw(path, 1, "Refunds take fourteen days."))[1]
    finally:
        renderer.close()
