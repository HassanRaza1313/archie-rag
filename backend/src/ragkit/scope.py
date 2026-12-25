"""Which documents one question is about (E3): the folder or kind a person picked, or a document they named.

A person's own choice always holds. A document named in the question ("what does the travel policy say about…") is
Archie's reading of it, so the agent searches everything after all when that document has no good answer.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from pathlib import PurePosixPath
from typing import Any

from ragkit.access import Hidden, folder_choices, inside
from ragkit.textutil import split_sentences

CHOICES = ("folder", "kind")  # chat filters answered here; any others match fields stored with each passage
MAX_NAMED = 5  # more matches than this and the words are not a document's name

_WORDS = re.compile(r"\w+")
# shortcut: English cues only; a file name with its ending ("rules.pdf") works in every language.
_BEFORE = re.compile(r"\b(?:in|from|within|per|see|check|of|according to)(?: the| our| my| this)?$")
_AFTER = re.compile(r"^(?:say|says|state|states|mention|mentions|cover|covers)\b")
_CUE = re.compile(r"\b(?:in|from|within|per|see|check|of|according|says?|states?|mentions?|covers?)\b")
_POINTS_AT_FILE = re.compile(r"\w\.[A-Za-z]\w{1,4}\b")


def _plain(text: str) -> str:
    return " ".join(_WORDS.findall(text.casefold().replace("_", " ")))


def picked(reports: Sequence[dict[str, Any]], filters: dict[str, Any]) -> list[str]:
    """The documents in the chosen folder and of the chosen kind."""
    folder, kind = filters.get("folder"), filters.get("kind")
    return [
        row["uri"]
        for row in reports
        if (not folder or inside(row["uri"], folder)) and (not kind or row["report"].get("kind") == kind)
    ]


def may_name_document(question: str) -> bool:
    """A cheap first look, so most questions never load the list of documents."""
    plain = _plain(question)
    return bool(_POINTS_AT_FILE.search(question) or _CUE.search(plain))


def named(question: str, reports: Sequence[dict[str, Any]], hidden: Hidden) -> list[str]:
    """Documents the question points at by title or file name.

    Sharing words with a title is not enough: "what is the refund policy for shoes?" is about refunds wherever they are
    written down, "what does the refund policy say about shoes?" is about one document.
    """
    raw, plain = question.casefold(), _plain(question)
    found: list[str] = []
    for row in reports:
        uri = row["uri"]
        if hidden.covers(uri):
            continue
        path = PurePosixPath(uri.rpartition("://")[2])
        if path.suffix and re.search(rf"(?<![\w-]){re.escape(path.name.casefold())}(?!\w)", raw):
            found.append(uri)
            continue
        names = {_plain(path.stem), _plain(str(row["report"].get("title") or ""))}
        if any(_pointed_at(plain, name) for name in names if " " in name):
            found.append(uri)
    return found if len(found) <= MAX_NAMED else []


def _pointed_at(plain: str, name: str) -> bool:
    for match in re.finditer(rf"\b{re.escape(name)}\b", plain):
        if _AFTER.match(plain[match.end() :].strip()):
            return True
        if _BEFORE.search(plain[: match.start()].strip()):
            return True
    return False


def referred(text: str, reports: Sequence[dict[str, Any]], hidden: Hidden) -> list[tuple[str, str]]:
    """(document, the sentence) for each other document a passage refers to by its full title or file name.

    Titles of one word are too common to be a reference."""
    whole = f" {_plain(text)} "
    found = []
    for row in reports:
        path = PurePosixPath(row["uri"].rpartition("://")[2])
        names = {_plain(path.stem), _plain(str(row["report"].get("title") or ""))}
        name = next((name for name in names if " " in name and f" {name} " in whole), None)
        if (
            name is None
            and path.suffix
            and re.search(rf"(?<![\w-]){re.escape(path.name.casefold())}(?!\w)", text.casefold())
        ):
            name = _plain(path.name)
        if name and not hidden.covers(row["uri"]):
            sentence = next((s for s in split_sentences(text) if f" {name} " in f" {_plain(s)} "), text[:300])
            found.append((row["uri"], sentence))
    return found


def choices(reports: Sequence[dict[str, Any]], hidden: Hidden) -> dict[str, list[str]]:
    """What a reader can pick from: their folders, and the kinds of document in them."""
    seen = [row for row in reports if not hidden.covers(row["uri"])]
    kinds = sorted({str(row["report"]["kind"]) for row in seen if row["report"].get("kind")})
    return {"folders": folder_choices([row["uri"] for row in seen]), "kinds": kinds if len(kinds) > 1 else []}
