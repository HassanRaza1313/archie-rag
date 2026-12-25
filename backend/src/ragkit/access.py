"""Who may see which documents (C3): folders limited to some people, enforced under every search.

A rule names a folder of a chatbot's documents and the people who may see it. Editors and owners manage the
documents, so they see everything; share links and "ask" keys belong to no one, so they never see a limited folder.
When rules overlap, a reader needs every one of them: a rule inside a limited folder can only narrow it.
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ragkit.storage import Database


@dataclass(frozen=True)
class Reader:
    """Whose eyes an answer is for. The default is a stranger, so a forgotten argument hides rather than shows."""

    user_id: str | None = None
    sees_all: bool = False


STRANGER = Reader()
MANAGER = Reader(sees_all=True)


def inside(uri: str, folder: str) -> bool:
    """Whether a document is this one or lies in this folder ("hr" holds "hr/pay.pdf", not "hr-news.md")."""
    return uri == folder or uri.startswith(folder if folder.endswith("/") else f"{folder}/")


@dataclass(frozen=True)
class Hidden:
    """What one reader must not get from one chatbot's documents."""

    folders: tuple[str, ...] = ()
    # Known documents in those folders: the search skips them, so a reader still gets a full set of results.
    # shortcut: sent with every search, fine for thousands; past ~50,000 limited documents, index each one's folders.
    uris: tuple[str, ...] = field(default=(), compare=False)

    def covers(self, uri: Any) -> bool:
        """The rule itself, asked again of every result: it holds for documents indexed a moment ago too."""
        return bool(self.folders) and (not isinstance(uri, str) or any(inside(uri, f) for f in self.folders))


NOTHING = Hidden()


def hidden_from(db: Database, kb: dict[str, Any], reader: Reader) -> Hidden:
    if reader.sees_all:
        return NOTHING
    rules = db.access_rules(kb["id"])
    folders = tuple(sorted(rule["folder"] for rule in rules if reader.user_id not in rule["people"]))
    if not folders or not kb["active_collection"]:
        return Hidden(folders)
    known = db.indexed_documents(kb["active_collection"])
    return Hidden(folders, tuple(uri for uri in known if any(inside(uri, folder) for folder in folders)))


def view_key(hidden: Sequence[Hidden]) -> str:
    """Names what a reader sees, so an answer is only reused for people who see the same; "" when nothing is hidden."""
    if not any(h.folders for h in hidden):
        return ""
    return hashlib.sha256(repr([h.folders for h in hidden]).encode()).hexdigest()[:10]


def folder_choices(uris: Sequence[str]) -> list[str]:
    """Every folder that holds a document, for the owner to pick from."""
    found: set[str] = set()
    for uri in uris:
        scheme, separator, path = uri.rpartition("://")
        parts = path.split("/")
        found.update(scheme + separator + "/".join(parts[:end]) for end in range(1, len(parts)))
    return sorted(found)
