"""Data sources: discover documents to index.

A source yields ``DocumentRef``s. Add a source type by writing a ``discover`` function and registering it
in ``SOURCES``; its options live on ``SourceConfig``.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ragkit import connections
from ragkit.config import FILE_TYPES, SourceConfig
from ragkit.connectors import ACCOUNT_KINDS, CONNECTORS, Account, ConnectorError, fetch
from ragkit.settings import Settings
from ragkit.web import WebError, crawl_site

if TYPE_CHECKING:
    from ragkit.storage import Database


class SourceError(ValueError):
    """The source is misconfigured or not allowed; the message is safe to show to users."""


@dataclass(frozen=True)
class DocumentRef:
    uri: str  # stable id: path relative to the source root (POSIX separators), or the item's address
    path: Path
    size: int
    fields: dict[str, Any] = field(default_factory=dict, compare=False)  # structured data from a connector

    dated_by_copy: bool = field(default=False, compare=False)  # an upload: its file time is when it was uploaded

    def content_hash(self) -> str:
        return file_hash(self.path)


def file_hash(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def original_file(config: SourceConfig, settings: Settings, kb_id: str, payload: dict[str, Any]) -> Path:
    """The file an indexed passage was read from, still inside the folder its source may read."""
    if stored := payload.get("stored_as"):
        root = (settings.state_dir / ("web" if config.type == "website" else "sources") / kb_id).resolve()
        path = (root / str(stored)).resolve()
    else:
        root = resolve_root(config, settings, kb_id)
        path = (root / str(payload.get("document_uri"))).resolve()
    if root not in path.parents or not path.is_file():
        raise SourceError("the original document is no longer there")
    return path


def resolve_root(config: SourceConfig, settings: Settings, kb_id: str) -> Path:
    """The folder to read, guaranteed to be inside an allowed data root (or the KB's upload folder)."""
    if config.type == "uploads":
        root = (settings.uploads_dir / kb_id).resolve()
        root.mkdir(parents=True, exist_ok=True)
        return root
    root = Path(config.path).expanduser().resolve()
    allowed = [Path(item).expanduser().resolve() for item in settings.data_roots]
    if not any(root == base or base in root.parents for base in allowed):
        roots = ", ".join(str(base) for base in allowed)
        raise SourceError(f"'{config.path}' is outside the allowed data roots ({roots}); set RAG_DATA_ROOTS")
    if not root.is_dir():
        raise SourceError(f"folder '{config.path}' does not exist")
    return root


def discover_folder(root: Path, config: SourceConfig) -> Iterator[DocumentRef]:
    suffixes = {suffix.lower() for suffix in config.file_types}
    candidates = root.rglob("*") if config.recursive else root.glob("*")
    for path in sorted(candidates):
        if not path.is_file() or path.suffix.lower() not in suffixes:
            continue
        uri = path.relative_to(root).as_posix()
        if config.include and not any(fnmatch.fnmatch(uri, pattern) for pattern in config.include):
            continue
        if any(fnmatch.fnmatch(uri, pattern) for pattern in config.exclude):
            continue
        yield DocumentRef(uri, path, path.stat().st_size, dated_by_copy=config.type == "uploads")


def count_files(folder: Path, limit: int = 1000) -> int:
    """Supported files under ``folder``, counting at most ``limit``; hidden folders are skipped."""
    count = seen = 0
    for _, dirs, names in os.walk(folder):
        dirs[:] = [name for name in dirs if not name.startswith(".")]
        for name in names:
            seen += 1
            count += Path(name).suffix.lower() in FILE_TYPES
            # shortcut: stops after 20k entries so huge trees stay fast; the UI then shows a lower bound.
            if count >= limit or seen >= 20_000:
                return count
    return count


def list_folders(settings: Settings, path: str | None) -> dict[str, object]:
    """One level of the folder tree inside the allowed data roots, for the folder picker."""
    roots = [Path(item).expanduser().resolve() for item in settings.data_roots]
    if not path:
        folders = [root for root in roots if root.is_dir()]
        return {"path": None, "parent": None, "files": 0, "folders": [_folder(p, str(p)) for p in folders]}
    folder = resolve_root(SourceConfig(type="local_folder", path=path), settings, "")
    children = sorted(p for p in folder.iterdir() if p.is_dir() and not p.name.startswith("."))
    return {
        "path": str(folder),
        "parent": None if folder in roots else str(folder.parent),
        "files": count_files(folder),
        "folders": [_folder(p, p.name) for p in children[:200]],
    }


def _folder(path: Path, name: str) -> dict[str, object]:
    return {"name": name, "path": str(path), "files": count_files(path)}


SOURCES: dict[str, Callable[[Path, SourceConfig], Iterator[DocumentRef]]] = {
    "local_folder": discover_folder,
    "uploads": discover_folder,
}


def load_account(db: Database, settings: Settings, account_id: str, source_type: str) -> Account:
    """The account a connector source names, with its secret decrypted for this run."""
    row = db.get_source_account(account_id) if account_id else None
    needed = CONNECTORS[source_type].account
    if row is None:
        raise SourceError(f"choose a {ACCOUNT_KINDS[needed].label} account (owners add them in Preferences › Sources)")
    if row["kind"] != needed:
        raise SourceError(
            f"'{row['name']}' is a {ACCOUNT_KINDS[row['kind']].label} account, not {ACCOUNT_KINDS[needed].label}"
        )
    secret = connections.decrypt(settings, row["secret"])
    if secret is None:
        raise SourceError(f"the credentials of '{row['name']}' can't be read on this machine; add the account again")
    return Account(row["kind"], row["settings"], json.loads(secret))


def check_connector(config: SourceConfig, settings: Settings, db: Database) -> None:
    """Quick checks before a build: the account suits the source and can be read, and a location is given.
    The account was tested live when it was added; the service itself is first read by the build."""
    load_account(db, settings, config.account, config.type)
    if config.type == "database":
        from ragkit.connectors.database import read_only_query

        try:
            read_only_query(config.location)
        except ConnectorError as exc:
            raise SourceError(str(exc)) from exc
    elif not config.location.strip() and config.type != "notion":
        raise SourceError(f"enter what to read: {CONNECTORS[config.type].location}")


def discover(config: SourceConfig, settings: Settings, kb_id: str, db: Database | None = None) -> list[DocumentRef]:
    if config.type in CONNECTORS:
        if db is None:
            raise SourceError("connector sources need the database")
        account = load_account(db, settings, config.account, config.type)
        folder = settings.state_dir / "sources" / kb_id
        try:
            items = fetch(config.type, account, config.location, folder, config.max_pages)
        except ConnectorError as exc:
            raise SourceError(str(exc)) from exc
        return [DocumentRef(item.uri, item.path, item.path.stat().st_size, item.fields) for item in items]
    if config.type == "website":
        try:
            pages = crawl_site(config, settings.state_dir / "web" / kb_id, settings.web_allow_private)
        except WebError as exc:
            raise SourceError(str(exc)) from exc
        return [DocumentRef(uri=url, path=path, size=path.stat().st_size) for url, path in pages]
    return list(SOURCES[config.type](resolve_root(config, settings, kb_id), config))
