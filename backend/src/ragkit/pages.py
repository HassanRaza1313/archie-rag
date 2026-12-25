"""The original page behind a passage (G4), and the date a document carries (G5).

A page is drawn on request from the file itself, with the passage's words marked where the text layer places them.
Drawing runs in its own process: a damaged or hostile file can crash or hang that process, never the API.
"""

from __future__ import annotations

import asyncio
import io
import re
import zipfile
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from datetime import UTC, datetime
from difflib import SequenceMatcher
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ragkit.formats import IMAGE_TYPES, parse_xml
from ragkit.isolation import limit_memory, terminate

if TYPE_CHECKING:
    from ragkit.parsing import ParsedDocument
    from ragkit.sources import DocumentRef

MAX_PIXELS = 1600  # longest side of a drawn page
RENDER_TIMEOUT_S = 30
MIN_RUN = 3  # words in a row that must match before they are marked, so common words alone never are
MARK = (255, 214, 10)
Box = tuple[float, float, float, float]  # left, bottom, right, top in PDF points


class PageError(LookupError):
    pass


def can_show(file_type: str) -> bool:
    return file_type == "pdf" or f".{file_type}" in IMAGE_TYPES


def _word(text: str) -> str:
    return re.sub(r"\W+", "", text).lower()


def matched_words(page: list[str], passage: list[str]) -> list[int]:
    """Positions of the page's words that belong to the passage, matched in order and in runs."""
    blocks = SequenceMatcher(None, page, passage, autojunk=False).get_matching_blocks()
    return [i for block in blocks if block.size >= MIN_RUN for i in range(block.a, block.a + block.size)]


def _page_words(textpage: Any) -> tuple[list[str], list[Box]]:
    """The page's words with their boxes. pdfium marks a hyphenated line break with U+0002: one word, two boxes."""
    words: list[str] = []
    boxes: list[Box] = []
    text, box = "", None
    for index in range(textpage.count_chars() + 1):
        char = textpage.get_text_range(index, 1) if index < textpage.count_chars() else " "
        if char and not char.isspace():
            left, bottom, right, top = textpage.get_charbox(index)
            text += char
            box = (min(box[0], left), min(box[1], bottom), max(box[2], right), max(box[3], top)) if box else (
                left, bottom, right, top)  # fmt: skip
        elif text and box:
            if word := _word(text):
                words.append(word)
                boxes.append(box)
            text, box = "", None
    return words, boxes


def _lines(boxes: list[Box]) -> list[Box]:
    """Join the boxes of neighbouring words, so a sentence is one stroke and not a row of stamps."""
    lines: list[Box] = []
    for left, bottom, right, top in boxes:
        if lines:
            l0, b0, r0, t0 = lines[-1]
            height = max(top - bottom, t0 - b0)
            if min(top, t0) - max(bottom, b0) > 0.4 * min(top - bottom, t0 - b0) and -height < left - r0 < 2 * height:
                lines[-1] = (min(l0, left), min(b0, bottom), max(r0, right), max(t0, top))
                continue
        lines.append((left, bottom, right, top))
    return lines


def render(path: str, page_number: int, passage: str) -> tuple[bytes, bool]:
    """One page as a PNG, and whether the passage was found and marked on it."""
    from PIL import Image, ImageChops, ImageDraw

    marked = False
    if path.lower().endswith(".pdf"):
        import pypdfium2 as pdfium

        document = pdfium.PdfDocument(path)
        try:
            page = document[page_number - 1]
            width, height = page.get_size()
            scale = MAX_PIXELS / max(width, height)
            bitmap = page.render(scale=scale)
            image = bitmap.to_pil().convert("RGB")
            words, boxes = _page_words(page.get_textpage())
            wanted = [word for word in map(_word, passage.split()) if word]
            hits = [boxes[i] for i in matched_words(words, wanted)]
            if hits:
                marked = True
                place = bitmap.get_posconv(page)  # knows the page's rotation and crop
                marker = Image.new("RGB", image.size, "white")
                draw = ImageDraw.Draw(marker)
                for left, bottom, right, top in _lines(hits):
                    (x0, y0), (x1, y1) = place.to_bitmap(left, top), place.to_bitmap(right, bottom)
                    draw.rectangle((min(x0, x1) - 2, min(y0, y1) - 3, max(x0, x1) + 2, max(y0, y1) + 3), fill=MARK)
                image = ImageChops.multiply(image, marker)  # like a highlighter: the words stay readable
        finally:
            document.close()
    else:
        with Image.open(path) as original:
            original.seek(min(page_number - 1, getattr(original, "n_frames", 1) - 1))
            image = original.convert("RGB")
        image.thumbnail((MAX_PIXELS, MAX_PIXELS))
    buffer = io.BytesIO()
    image.save(buffer, "PNG")
    return buffer.getvalue(), marked


class PageRenderer:
    """Draws pages one at a time in a child process, started on first use."""

    def __init__(self, memory_mb: int = 0) -> None:
        self._memory_mb = memory_mb
        self._pool: ProcessPoolExecutor | None = None
        self._lock = asyncio.Lock()

    async def draw(self, path: Path, page: int, passage: str) -> tuple[bytes, bool]:
        async with self._lock:
            if self._pool is None:
                self._pool = ProcessPoolExecutor(1, initializer=limit_memory, initargs=(self._memory_mb,))
            try:
                future = asyncio.get_running_loop().run_in_executor(self._pool, render, str(path), page, passage)
                return await asyncio.wait_for(future, RENDER_TIMEOUT_S)
            except (TimeoutError, BrokenProcessPool) as exc:
                self.close()
                raise PageError("this page could not be drawn") from exc
            except Exception as exc:
                raise PageError(f"this page could not be drawn ({type(exc).__name__})") from exc

    def close(self) -> None:
        if self._pool:
            terminate(self._pool)
            self._pool = None


# Dates

_PDF_DATE = re.compile(r"D:(\d{4})(\d{2})?(\d{2})?")
_OFFICE_PARTS = {"docProps/core.xml": "modified", "meta.xml": "date"}  # Microsoft Office; OpenDocument, EPUB aside
DATE_FIELDS = ("updated", "modified", "last_edited_time")  # what connectors record


def _plausible(year: int, month: int, day: int) -> str | None:
    try:
        found = datetime(year, month, day, tzinfo=UTC)
    except ValueError:
        return None
    return found.date().isoformat() if datetime(1990, 1, 1, tzinfo=UTC) <= found <= datetime.now(UTC) else None


def _parse_iso(value: object) -> str | None:
    match = re.match(r"(\d{4})-(\d{2})-(\d{2})", str(value or ""))
    return _plausible(*(int(part) for part in match.groups())) if match else None


def embedded_date(path: Path) -> str | None:
    """When the author last changed the document, as the file itself records it."""
    suffix = path.suffix.lower()
    try:
        if suffix == ".pdf":
            import pypdfium2 as pdfium

            document = pdfium.PdfDocument(path)
            try:
                raw = document.get_metadata_value("ModDate") or document.get_metadata_value("CreationDate")
            finally:
                document.close()
            match = _PDF_DATE.match(raw or "")
            return _plausible(*(int(part or 1) for part in match.groups())) if match else None
        if zipfile.is_zipfile(path):
            with zipfile.ZipFile(path) as archive:
                for name, tag in _OFFICE_PARTS.items():
                    if name in archive.namelist() and archive.getinfo(name).file_size < 1_000_000:
                        for element in parse_xml(archive.read(name)).iter():
                            if element.tag.rsplit("}", 1)[-1] == tag:
                                return _parse_iso(element.text)
    except Exception:  # a date is a nicety: a file that can't give one still gets read
        return None
    return None


def document_date(ref: DocumentRef, parsed: ParsedDocument) -> str | None:
    """The day a document was last changed: what its service says, then the file itself, then the file system."""
    for name in DATE_FIELDS:
        if found := _parse_iso(ref.fields.get(name)):
            return found
    if parsed.date or "://" in ref.uri or ref.dated_by_copy:  # a downloaded or uploaded copy is as new as the copying
        return parsed.date
    return _file_date(ref.path)


def _file_date(path: Path) -> str | None:
    changed = datetime.fromtimestamp(path.stat().st_mtime, UTC)
    return _plausible(changed.year, changed.month, changed.day)
