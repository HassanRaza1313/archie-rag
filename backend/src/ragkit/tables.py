"""Spreadsheets and record fields as real tables, and questions about them answered by a query (F5).

Reading rows of numbers as text is where answers about totals and counts go wrong. So every sheet is also kept as a
table, next to the index it belongs to; the model writes one query, and SQLite does the arithmetic. The query runs on
read-only files, through views, under an authorizer that allows nothing but reading those views.
"""

from __future__ import annotations

import contextlib
import csv
import datetime as dt
import io
import json
import re
import sqlite3
import time
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ragkit.access import Hidden

MAX_ROWS = 200_000  # per sheet; a longer one is left to search, because a partial table gives wrong totals
MAX_COLUMNS = 200
RESULT_ROWS = 50
QUERY_TIMEOUT_S = 5.0
PROMPT_TABLES = 12  # tables described to the model, the best-matching first
MAX_ATTACHED = 9  # SQLite's own limit is 10. shortcut: a chatbot searching more groups calculates over the first 9
MISSING = {"", "-", "–", "—", "n/a", "na", "null", "none", "#n/a", "nan"}
_TOTAL_ROW = re.compile(r"^(grand |sub-?|overall )?totals?\b\W*$", re.IGNORECASE)
_SIGN = "[$€£¥₹%]|USD|EUR|GBP|JPY|CNY|INR|PKR|AED|SAR|CHF|CAD|AUD"  # named codes only: SKU123 is not an amount
_UNIT = re.compile(rf"^({_SIGN})?\s*(.*?)\s*({_SIGN})?$")
_PLAIN = re.compile(r"^[+-]?(0|[1-9]\d*|[1-9]\d{0,2}(,\d{3})+)(\.\d+)?$")  # 1234.5 or 1,234.5; not 00123, a code
_COMMA = re.compile(r"^[+-]?(0|[1-9]\d*|[1-9]\d{0,2}(\.\d{3})+)(,\d+)?$")  # 1234,5 or 1.234,5

QUERY_PROMPT = """You turn questions into SQLite queries. These tables come from the user's documents:

{tables}

Question: {question}

If answering needs counting, adding up, averaging, comparing, ranking or filtering rows of these tables, reply with \
one SELECT statement and nothing else. Use only the names above, exactly as written and without quotes. Name each \
result column after what it holds, and include the column that names each row. Otherwise reply with exactly: NONE"""

FIX_PROMPT = """{prompt}

You replied:
{query}

SQLite answered: {error}
Reply with the corrected SELECT statement only, or NONE."""


@dataclass
class Table:
    """One sheet: named columns, and rows of numbers, text and missing values."""

    name: str
    columns: list[str]
    rows: list[list[Any]]
    units: dict[str, str] = field(default_factory=dict)


@dataclass
class Result:
    columns: list[str]
    rows: list[tuple[Any, ...]]
    query: str
    sources: list[dict[str, Any]]  # the stored tables the query read
    more: bool = False


class QueryError(ValueError):
    pass


# Reading


def read_tables(path: Path) -> tuple[list[Table], list[str]]:
    """The tables in a spreadsheet file, and what a reader should know about sheets that gave none."""
    suffix = path.suffix.lower()
    tables, warnings = [], []
    for name, rows in _xlsx(path) if suffix == ".xlsx" else _csv(path) if suffix in (".csv", ".tsv") else ():
        kept: list[list[Any]] = []
        for row in rows:
            if len(kept) > MAX_ROWS:
                break
            if any(not _missing(cell) for cell in row):
                kept.append(row[:MAX_COLUMNS])
        if len(kept) > MAX_ROWS:
            warnings.append(f"'{name}' has more than {MAX_ROWS:,} rows, so totals are not calculated from it")
        elif table := to_table(name, kept):
            tables.append(table)
    return tables, warnings


def _csv(path: Path) -> Iterator[tuple[str, Iterable[list[Any]]]]:
    text = path.read_text(encoding="utf-8-sig", errors="replace")
    if text.strip():
        yield path.stem, csv.reader(io.StringIO(text), delimiter=csv_delimiter(path, text))


def csv_delimiter(path: Path, text: str) -> str:
    if path.suffix.lower() == ".tsv":
        return "\t"
    try:
        return csv.Sniffer().sniff(text[:4096], delimiters=",;\t|").delimiter
    except csv.Error:  # one column, or too irregular to tell
        return ","


def _xlsx(path: Path) -> Iterator[tuple[str, Iterable[list[Any]]]]:
    from openpyxl import load_workbook

    book = load_workbook(path, read_only=True, data_only=True)  # data_only: a formula's last calculated value
    try:
        for sheet in book.worksheets:
            if sheet.sheet_state == "visible":
                yield sheet.title, (list(row) for row in sheet.iter_rows(values_only=True))
    finally:
        book.close()


def _missing(cell: Any) -> bool:
    return cell is None or (isinstance(cell, str) and cell.strip().lower() in MISSING)


def to_table(name: str, rows: list[list[Any]]) -> Table | None:
    """The sheet's main table: its header is the first row about as wide as the rows below it."""
    width = max((sum(not _missing(cell) for cell in row) for row in rows[:50]), default=0)
    start = next(
        (
            i
            for i, row in enumerate(rows[:20])
            if sum(isinstance(cell, str) and not _missing(cell) for cell in row) >= max(2, 0.6 * width)
        ),
        None,
    )
    if start is None or start + 1 >= len(rows):
        return None
    header, body = rows[start], rows[start + 1 :]
    used = [i for i, cell in enumerate(header) if not _missing(cell)]
    columns = identifiers([str(header[i]) for i in used])
    table = Table(name, columns, [])
    series = []
    for column, i in zip(columns, used, strict=True):
        values, unit = to_values([row[i] if i < len(row) else None for row in body])
        series.append(values)
        if unit:
            table.units[column] = unit
    for values_row in zip(*series, strict=True):
        first = next((value for value in values_row if value is not None), None)
        if first is None or (isinstance(first, str) and _TOTAL_ROW.match(first)):
            continue  # a sheet's own total row would be counted twice
        table.rows.append(list(values_row))
    return table if table.rows else None


def identifiers(names: Iterable[str], taken: Iterable[str] = ()) -> list[str]:
    """Names a model can write in SQL without quoting: 'Unit price (€)' becomes unit_price."""
    seen, result = {name.lower() for name in taken}, []
    for name in names:
        base = re.sub(r"\W+", "_", name.strip().lower()).strip("_")[:48] or "column"
        if base[0].isdigit() or _RESERVED.fullmatch(base):
            base = f"c_{base}"
        unique, n = base, 2
        while unique in seen:
            unique, n = f"{base}_{n}", n + 1
        seen.add(unique)
        result.append(unique)
    return result


_RESERVED = re.compile(
    r"all|and|as|asc|between|by|case|check|column|default|desc|distinct|else|end|exists|from|"
    r"group|having|in|index|into|is|join|limit|not|null|on|or|order|primary|references|select|set|"
    r"table|then|to|transaction|union|unique|update|using|values|when|where|with"
)


def to_values(cells: list[Any]) -> tuple[list[Any], str | None]:
    """A column's values: numbers only when every cell is one, in one notation and one unit; otherwise text."""
    present = [cell for cell in cells if not _missing(cell)]
    if any(isinstance(cell, str) for cell in present):
        texts = [str(cell).strip() for cell in present]
        parts = [match.groups(default="") for text in texts if (match := _UNIT.match(text))]
        units = {before or after for before, _, after in parts}
        numbers = [number for _, number, _ in parts]
        for pattern, group, point in ((_PLAIN, ",", "."), (_COMMA, ".", ",")):
            if len(parts) == len(texts) and len(units) == 1 and all(pattern.match(number) for number in numbers):
                parsed = iter(_number(float(n.replace(group, "").replace(point, "."))) for n in numbers)
                return [None if _missing(cell) else next(parsed) for cell in cells], units.pop() or None
    # shortcut: a date written as text stays as written unless it is ISO; 03/04/2024 could be either month.
    return [None if _missing(cell) else _cell(cell) for cell in cells], None


def _number(value: float) -> int | float:
    return int(value) if value.is_integer() and abs(value) < 2**53 else value


def _cell(cell: Any) -> Any:
    if isinstance(cell, bool):
        return "yes" if cell else "no"
    if isinstance(cell, dt.datetime):
        return cell.date().isoformat() if cell.time() == dt.time() else cell.isoformat(" ", "seconds")
    if isinstance(cell, dt.date | dt.time):
        return cell.isoformat()
    if isinstance(cell, int | float):
        return cell
    return " ".join(str(cell).split())


# Storing


_SCHEMA = """
CREATE TABLE IF NOT EXISTS _tables (
    id INTEGER PRIMARY KEY, uri TEXT NOT NULL, content_hash TEXT NOT NULL, file TEXT NOT NULL, sheet TEXT NOT NULL,
    date TEXT, columns TEXT NOT NULL, units TEXT NOT NULL, row_count INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS _records (
    uri TEXT PRIMARY KEY, content_hash TEXT NOT NULL, name TEXT NOT NULL, date TEXT, fields TEXT NOT NULL);
"""


class TableStore:
    """One SQLite file per index, made and dropped with it."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder

    def path(self, collection: str) -> Path:
        return self.folder / f"{collection}.db"

    def has(self, collection: str) -> bool:
        return self.path(collection).exists()

    @contextlib.contextmanager
    def _write(self, collection: str) -> Iterator[sqlite3.Connection]:
        self.folder.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path(collection), timeout=30)
        try:
            with conn:
                conn.executescript(_SCHEMA)
                conn.execute("BEGIN IMMEDIATE")
                yield conn
        finally:
            conn.close()

    def save(
        self,
        collection: str,
        uri: str,
        content_hash: str,
        name: str,
        date: str | None,
        tables: list[Table],
        fields: dict[str, Any],
        clean: Callable[[str], str | None] = lambda text: text,
    ) -> None:
        """Replace a document's tables and record. ``clean`` redacts, or drops, each text cell."""

        def value(cell: Any) -> Any:
            return clean(cell) if isinstance(cell, str) else cell

        if not tables and not fields and not self.has(collection):
            return
        with self._write(collection) as conn:
            _forget(conn, [uri])
            for table in tables:
                row = (uri, content_hash, name, table.name, date, json.dumps(table.columns), json.dumps(table.units))
                table_id = conn.execute(
                    "INSERT INTO _tables (uri, content_hash, file, sheet, date, columns, units, row_count) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (*row, len(table.rows)),
                ).lastrowid
                # Text compares without case, so 'berlin' in a question finds 'Berlin' in the sheet.
                spec = ", ".join(f'"{column}" COLLATE NOCASE' for column in table.columns)
                conn.execute(f'CREATE TABLE "t{table_id}" ({spec})')
                marks = ", ".join("?" * len(table.columns))
                conn.executemany(
                    f'INSERT INTO "t{table_id}" VALUES ({marks})',  # noqa: S608  (names are our own identifiers)
                    ([value(cell) for cell in cells] for cells in table.rows),
                )
            if fields:
                kept = {key: value(_cell(item)) for key, item in fields.items() if not isinstance(item, list | dict)}
                kept |= {
                    key: value(", ".join(map(str, item))) for key, item in fields.items() if isinstance(item, list)
                }
                conn.execute(
                    "INSERT INTO _records VALUES (?, ?, ?, ?, ?)", (uri, content_hash, name, date, json.dumps(kept))
                )

    def forget(self, collection: str, uris: list[str]) -> None:
        if uris and self.has(collection):
            with self._write(collection) as conn:
                _forget(conn, uris)

    def drop(self, collection: str) -> None:
        self.path(collection).unlink(missing_ok=True)

    def drop_prefix(self, prefix: str) -> None:
        for path in self.folder.glob("*.db"):
            if path.name.startswith(prefix):
                path.unlink(missing_ok=True)


def _forget(conn: sqlite3.Connection, uris: list[str]) -> None:
    for uri in uris:
        for (table_id,) in conn.execute("SELECT id FROM _tables WHERE uri = ?", (uri,)).fetchall():
            conn.execute(f'DROP TABLE IF EXISTS "t{int(table_id)}"')
        conn.execute("DELETE FROM _tables WHERE uri = ?", (uri,))
        conn.execute("DELETE FROM _records WHERE uri = ?", (uri,))


# Asking


@dataclass
class View:
    name: str
    columns: list[str]
    about: str  # what the model is told
    source: dict[str, Any]
    samples: dict[str, list[Any]] = field(default_factory=dict)


class Workspace:
    """The tables of some indexes, open for one question. ``hidden`` holds (uri, content hash) pairs to leave out."""

    def __init__(
        self, collections: list[tuple[str, Path]], hidden: set[tuple[str, str]], unseen: Sequence[Hidden] = ()
    ) -> None:
        """``collections`` pairs a chatbot's name with its table file; ``unseen`` is what the reader may not see."""
        self._unseen = unseen
        self.views: list[View] = []
        self._conn = sqlite3.connect(":memory:", check_same_thread=False, uri=True)
        try:
            for number, (group, path) in enumerate(collections[:MAX_ATTACHED]):
                self._conn.execute(f"ATTACH ? AS k{number}", (f"{path.resolve().as_uri()}?mode=ro",))
                self._add_sheets(f"k{number}", group, hidden)
                self._add_records(f"k{number}", group, hidden)
        except BaseException:
            self._conn.close()
            raise

    def close(self) -> None:
        self._conn.close()

    def _name(self, wanted: str) -> str:
        return identifiers([wanted], (view.name for view in self.views))[0]

    def _add_sheets(self, schema: str, group: str, hidden: set[tuple[str, str]]) -> None:
        rows = self._conn.execute(
            "SELECT id, uri, content_hash, file, sheet, date, columns, units, row_count "  # noqa: S608
            f"FROM {schema}._tables ORDER BY id"
        ).fetchall()
        for table_id, uri, content_hash, file, sheet, date, columns_json, units_json, count in rows:
            if (uri, content_hash) in hidden or any(rule.covers(uri) for rule in self._unseen):
                continue
            columns, units = json.loads(columns_json), json.loads(units_json)
            stem = Path(file).stem
            name = self._name(sheet if sheet == stem else f"{stem} {sheet}")
            self._conn.execute(f'CREATE TEMP VIEW "{name}" AS SELECT * FROM {schema}."t{table_id}"')  # noqa: S608
            where = file if sheet == stem else f"{file}, sheet {sheet}"
            about = f"{where}, {count:,} rows" + "".join(f"; {column} in {unit}" for column, unit in units.items())
            source = {"document_uri": uri, "file_name": file, "section": None if sheet == stem else sheet,
                      "document_date": date, "group": group, "rows": count}  # fmt: skip
            self.views.append(View(name, columns, about, source))

    def _add_records(self, schema: str, group: str, hidden: set[tuple[str, str]]) -> None:
        rows = self._conn.execute(f"SELECT uri, content_hash, fields FROM {schema}._records").fetchall()  # noqa: S608
        shown = [
            (uri, json.loads(fields))
            for uri, digest, fields in rows
            if (uri, digest) not in hidden and not any(rule.covers(uri) for rule in self._unseen)
        ]
        keys = list(dict.fromkeys(key for _, fields in shown for key in fields))[:MAX_COLUMNS]
        if not keys:
            return
        left_out = [uri for uri, digest, _ in rows if (uri, digest) in hidden]
        self._conn.execute(f"CREATE TEMP TABLE _hidden_{schema} (uri TEXT PRIMARY KEY)")
        self._conn.executemany(f"INSERT INTO _hidden_{schema} VALUES (?)", [(uri,) for uri in left_out])  # noqa: S608
        columns = identifiers(keys, ["document", "last_changed"])
        name = self._name("records" if len(self.views) == 0 or not group else f"{group} records")
        picks = "".join(
            f', json_extract(fields, {_literal("$." + json.dumps(key))}) COLLATE NOCASE AS "{column}"'
            for key, column in zip(keys, columns, strict=True)
        )
        self._conn.execute(
            f'CREATE TEMP VIEW "{name}" AS SELECT name AS document, date AS last_changed{picks} '  # noqa: S608
            f"FROM {schema}._records WHERE uri NOT IN (SELECT uri FROM temp._hidden_{schema})"
        )
        source = {"file_name": "All documents", "group": group, "rows": len(shown)}
        about = f"one row per document, {len(shown):,} rows"
        self.views.append(View(name, ["document", "last_changed", *columns], about, source))

    def describe(self, question: str) -> str:
        """The tables most like the question, with a few values of each text column so filters are spelled right."""
        words = {word.rstrip("s") for word in re.findall(r"\w{3,}", question.lower())}

        def overlap(view: View) -> int:
            own = re.findall(r"[^\W_]{3,}", " ".join([view.name, *view.columns]).lower())
            return len(words & {word.rstrip("s") for word in own})

        chosen = sorted(self.views, key=overlap, reverse=True)[:PROMPT_TABLES]
        return "\n\n".join(self._describe(view) for view in chosen)

    def _describe(self, view: View) -> str:
        lines = [f"{view.name}  -- {view.about}"]
        for column in view.columns[:40]:
            values = [
                row[0]
                for row in self._conn.execute(
                    f'SELECT "{column}" FROM (SELECT "{column}" FROM "{view.name}" LIMIT 2000) '  # noqa: S608
                    f'WHERE "{column}" IS NOT NULL GROUP BY 1 ORDER BY COUNT(*) DESC LIMIT 6'
                )
            ]
            kind = "number" if values and all(isinstance(v, int | float) for v in values) else "text"
            lines.append(f"  {column} {kind}, e.g. {', '.join(str(v)[:40] for v in values)}")
        return "\n".join(lines)

    def run(self, query: str) -> Result:
        """Run one SELECT over the views; anything else is refused by SQLite itself."""
        known = {name.lower() for view in self.views for name in (view.name, *view.columns)}
        aliases = {a.lower() for a in re.findall(r'\bAS\s+"([^"]+)"', query, re.IGNORECASE)}
        for quoted in re.findall(r'"([^"]+)"', re.sub(r"'(?:[^']|'')*'", "''", query)):
            if quoted.lower() not in known | aliases:  # SQLite would take an unknown "name" for text and add up zeros
                raise QueryError(f"no such column: {quoted}")
        used: set[str] = set()
        reached: set[tuple[str | None, str | None]] = set()
        views = {view.name for view in self.views}

        def allow(action: int, first: str | None, second: str | None, schema: str | None, inside: str | None) -> int:
            if action in (sqlite3.SQLITE_SELECT, sqlite3.SQLITE_RECURSIVE):
                return sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_FUNCTION:
                return sqlite3.SQLITE_DENY if second in ("load_extension", "readfile") else sqlite3.SQLITE_OK
            if action == sqlite3.SQLITE_READ:
                if inside in views:
                    used.add(str(inside))
                    reached.add((schema, first))
                    return sqlite3.SQLITE_OK
                if not second and (schema, first) in reached:  # COUNT(*): rows of a table a view already opened
                    return sqlite3.SQLITE_OK
                if first in views or not schema:  # the view itself, or a WITH clause of the query's own
                    return sqlite3.SQLITE_OK
            return sqlite3.SQLITE_DENY

        deadline = time.monotonic() + QUERY_TIMEOUT_S
        self._conn.set_authorizer(allow)
        self._conn.set_progress_handler(lambda: time.monotonic() > deadline, 10_000)
        try:
            cursor = self._conn.execute(query)
            rows = cursor.fetchmany(RESULT_ROWS + 1)
            columns = [item[0] for item in cursor.description or ()]
        except (sqlite3.Error, sqlite3.Warning) as exc:
            raise QueryError(str(exc)) from exc
        finally:
            self._conn.set_progress_handler(None, 0)
            self._conn.set_authorizer(None)
        sources = [view.source for view in self.views if view.name in used]
        return Result(columns, rows[:RESULT_ROWS], query, sources, len(rows) > RESULT_ROWS)


def _literal(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def query_of(reply: str) -> str | None:
    """The statement in a model's reply, or None when it says the tables don't answer the question."""
    fenced = re.search(r"```(?:\w+)?\s*(.*?)```", reply, re.DOTALL)
    text = (fenced.group(1) if fenced else reply).strip().rstrip(";").strip()
    start = re.search(r"\b(SELECT|WITH)\b", text, re.IGNORECASE)
    return text[start.start() :] if start else None


def show(value: Any) -> str:
    if value is None:
        return "–"
    if isinstance(value, float):
        return str(_number(round(value, 6)))
    return str(value).replace("|", "\\|")


def as_text(question: str, result: Result) -> str:
    """The result as a passage: what it was worked out from, the numbers, and the query, so anyone can check it."""
    names = [
        " › ".join(part for part in (s["file_name"], s.get("section")) if part) + f" ({s['rows']:,} rows)"
        for s in result.sources
    ]
    lines = [f"Calculated from {', '.join(names)} to answer: {question}", ""]
    lines += [f"| {' | '.join(result.columns)} |", f"|{' --- |' * len(result.columns)}"]
    lines += [f"| {' | '.join(show(value) for value in row)} |" for row in result.rows]
    if result.more:
        lines += ["", f"There are more rows; these are the first {RESULT_ROWS}."]
    return "\n".join([*lines, "", f"Query: {' '.join(result.query.split())}"])


# Checking

_NUMBER = re.compile(r"(?<![\w.,])[+-]?\d+(?:[.,]\d+)*(?!\w)(?:\s*(thousand|million|billion)\b)?", re.IGNORECASE)
_SCALE = {"thousand": 1e3, "million": 1e6, "billion": 1e9}


def _readings(text: str) -> list[tuple[float, float]]:
    """What a written number may mean, each with how far off its rounding allows: 1,240 or 1.240 or 1,24."""
    readings = []
    for pattern, group, point in ((_PLAIN, ",", "."), (_COMMA, ".", ",")):
        if pattern.match(text):
            plain = text.replace(group, "").replace(point, ".")
            readings.append((float(plain), 0.5 * 10.0 ** -len(plain.partition(".")[2])))
    return readings


def numbers_match(claim: str, evidence: str) -> bool | None:
    """Whether every number in a sentence stands in the evidence, allowing for rounding. None when it has none."""
    known = [value for match in _NUMBER.finditer(evidence) for value, _ in _readings(match[0].split()[0])]
    claimed = list(_NUMBER.finditer(claim))
    if not claimed:
        return None
    for match in claimed:
        scale = _SCALE.get((match[1] or "").lower(), 1.0)
        readings = _readings(match[0].split()[0])
        if readings and not any(
            abs(value * scale - other) <= (slack * scale if value % 1 or other % 1 or scale > 1 else 1e-9)
            for value, slack in readings
            for other in known
        ):
            return False
    return True
