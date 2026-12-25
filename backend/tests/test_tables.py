"""Questions answered from tables (F5): reading real-life sheets, the locked-down query, and the whole path."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from openpyxl import Workbook

from ragkit import tables
from ragkit.api import create_app
from ragkit.settings import Settings
from ragkit.tables import QueryError, TableStore, Workspace, numbers_match, query_of, read_tables, to_values
from tests.conftest import FakeRegistry
from tests.test_api import build, chat, create_kb

SALES = """City,Month,Revenue
Berlin,2025-01,"$1,200.50"
berlin,2025-02,"$800"
Paris,2025-01,"$2,500"
Oslo,2025-02,n/a
Total,,"$4,500.50"
"""


def workspace(tmp_path: Path, csv: str = SALES, name: str = "sales.csv", **saved: Any) -> Workspace:
    path = tmp_path / name
    path.write_text(csv, encoding="utf-8")
    store = TableStore(tmp_path / "tables")
    found, _ = read_tables(path)
    store.save("c", name, "h1", name, None, found, saved.pop("fields", {}), **saved)
    return Workspace([("", store.path("c"))], set())


# Reading


@pytest.mark.parametrize(
    ("cells", "values", "unit"),
    [
        (["1,200.50", "800", "N/A"], [1200.5, 800, None], None),
        (["1.200,50", "800", "-"], [1200.5, 800, None], None),
        (["€ 5", "€7"], [5, 7], "€"),
        (["12%", "7.5%"], [12, 7.5], "%"),
        (["00123", "00456"], ["00123", "00456"], None),  # codes keep their zeros
        (["SKU123", "SKU124"], ["SKU123", "SKU124"], None),
        (["$5", "€5"], ["$5", "€5"], None),  # two currencies don't add up
        (["12", "about 20"], ["12", "about 20"], None),  # one odd cell must not become a silent zero
        ([1, 2.5, None], [1, 2.5, None], None),
        ([dt.datetime(2025, 3, 1), True], ["2025-03-01", "yes"], None),
    ],
)
def test_columns_become_numbers_only_when_every_cell_is_one(
    cells: list[Any], values: list[Any], unit: str | None
) -> None:
    assert to_values(cells) == (values, unit)


def test_reads_a_workbook_the_way_people_make_them(tmp_path: Path) -> None:
    book = Workbook()
    sheet = book.active
    assert sheet is not None
    sheet.title = "Q1 Orders"
    for row in (
        ["Orders report"],
        [],
        ["Order No.", "Customer", "Unit price (€)", "Placed"],
        [1, "Ada", 10.5, dt.datetime(2025, 1, 2)],
        [2, "Ben", 20, dt.datetime(2025, 1, 3)],
        ["Grand total", None, 30.5, None],
    ):
        sheet.append(row)
    secret = book.create_sheet("Salaries")
    secret.append(["Name", "Pay"])
    secret.append(["Ada", 1])
    secret.sheet_state = "hidden"
    book.create_sheet("Empty")
    book.save(tmp_path / "orders.xlsx")

    (table,), warnings = read_tables(tmp_path / "orders.xlsx")
    assert table.name == "Q1 Orders" and table.columns == ["order_no", "customer", "unit_price", "placed"]
    assert table.rows == [[1, "Ada", 10.5, "2025-01-02"], [2, "Ben", 20, "2025-01-03"]] and not warnings


def test_a_sheet_too_long_to_keep_whole_is_not_kept_in_part(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tables, "MAX_ROWS", 3)
    (tmp_path / "a.csv").write_text(SALES)
    found, warnings = read_tables(tmp_path / "a.csv")
    assert not found and "more than 3 rows" in warnings[0]


# Querying


def test_sums_skip_the_sheets_own_total_and_ignore_case(tmp_path: Path) -> None:
    space = workspace(tmp_path)
    assert space.run("SELECT SUM(revenue) AS total FROM sales").rows == [(4500.5,)]
    grouped = space.run("SELECT city, SUM(revenue) AS r FROM sales GROUP BY city ORDER BY r DESC").rows
    assert [row[1] for row in grouped] == [2500, 2000.5, None]
    assert space.run("SELECT COUNT(*) FROM sales WHERE city = 'BERLIN'").rows == [(2,)]
    assert space.run(
        "WITH m AS (SELECT MAX(revenue) AS top FROM sales) SELECT city FROM sales, m WHERE revenue = top"
    ).rows
    space.close()


@pytest.mark.parametrize(
    "query",
    [
        "DELETE FROM sales",
        "DROP TABLE k0.t1",
        "UPDATE k0.t1 SET revenue = 0",
        "ATTACH 'other.db' AS other",
        "PRAGMA database_list",
        "SELECT 1; DROP TABLE k0.t1",
        "SELECT * FROM k0.t1",  # past the view, where hidden documents would show
        "SELECT COUNT(*) FROM k0.t1",
        "SELECT * FROM k0._tables",
        "SELECT * FROM k0.sqlite_master",
        "SELECT * FROM sqlite_temp_master",
        "SELECT load_extension('x')",
        "CREATE TEMP TABLE x AS SELECT * FROM sales",
        'SELECT SUM("revnue") FROM sales',  # SQLite alone would answer 0
        "SELECT nothing FROM sales",
    ],
)
def test_only_reads_of_the_views_run(tmp_path: Path, query: str) -> None:
    space = workspace(tmp_path)
    with pytest.raises(QueryError):
        space.run(query)
    assert space.run("SELECT COUNT(*) FROM sales").rows == [(4,)]
    space.close()


def test_a_query_that_never_ends_is_stopped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(tables, "QUERY_TIMEOUT_S", 0.2)
    space = workspace(tmp_path)
    with pytest.raises(QueryError, match="interrupted"):
        space.run("WITH RECURSIVE n(i) AS (SELECT 1 UNION ALL SELECT i + 1 FROM n) SELECT COUNT(*) FROM n")
    space.close()


def test_fields_of_records_can_be_counted_and_hidden_ones_are_not(tmp_path: Path) -> None:
    store = TableStore(tmp_path)
    for n, status in enumerate(["Open", "Open", "Done"]):
        fields = {"Status": status, "Story points": n, "labels": ["a", "b"]}
        store.save("c", f"jira://{n}", "h", f"T-{n}", "2025-01-01", [], fields)
    space = Workspace([("", store.path("c"))], {("jira://0", "h")})
    assert space.run("SELECT COUNT(*) FROM records WHERE status = 'open'").rows == [(1,)]
    assert space.run("SELECT document, labels FROM records WHERE story_points = 2").rows == [("T-2", "a, b")]
    assert "T-0" not in space.describe("open tickets")
    space.close()
    store.forget("c", ["jira://1", "jira://2"])
    space = Workspace([("", store.path("c"))], set())
    assert space.run("SELECT document FROM records").rows == [("T-0",)]
    space.close()


def test_two_chatbots_with_the_same_sheet_name_stay_apart(tmp_path: Path) -> None:
    store = TableStore(tmp_path)
    for name, amount in (("c1", "5"), ("c2", "7")):
        (tmp_path / "sales.csv").write_text(f"City,Revenue\nBerlin,{amount}\n")
        store.save(name, "sales.csv", "h", "sales.csv", None, read_tables(tmp_path / "sales.csv")[0], {})
    space = Workspace([("A", store.path("c1")), ("B", store.path("c2"))], set())
    result = space.run("SELECT a.revenue + b.revenue AS both FROM sales a, sales_2 b")
    assert result.rows == [(12,)] and [s["group"] for s in result.sources] == ["A", "B"]
    space.close()


def test_reads_the_query_out_of_a_chatty_reply() -> None:
    assert query_of("Sure!\n```sql\nSELECT 1;\n```\nHope it helps") == "SELECT 1"
    assert query_of("WITH a AS (SELECT 1) SELECT * FROM a;") == "WITH a AS (SELECT 1) SELECT * FROM a"
    assert query_of("NONE") is None


@pytest.mark.parametrize(
    ("claim", "matches"),
    [
        ("Revenue was $4,500.50 in total.", True),
        ("Revenue was about 4.501 in total.", True),  # 4.501 read the European way: rounded to the unit
        ("Revenue was 4,5 thousand in total.", True),
        ("Revenue was 4,600 in total.", False),
        ("Revenue was 4,500.50 across 9 cities.", False),
        ("Berlin did well.", None),
    ],
)
def test_figures_in_an_answer_are_compared_with_the_result(claim: str, matches: bool | None) -> None:
    assert numbers_match(claim, "| total |\n| 4500.5 |") is matches


# The whole path


def script(replies: dict[str, str]) -> Any:
    def reply(messages: list[dict[str, str]]) -> str:
        prompt = messages[-1]["content"]
        return next((answer for marker, answer in replies.items() if marker in prompt), "NONE")

    return reply


def test_a_total_is_calculated_cited_and_checked(settings: Settings, registry: FakeRegistry, corpus: Path) -> None:
    (corpus / "sales.csv").write_text(SALES)
    question = "What was the total revenue over all cities?"
    with TestClient(create_app(settings, providers=registry, in_process_worker=True)) as client:  # type: ignore[arg-type]
        kb = create_kb(client, corpus, cache={"enabled": False})
        assert build(client, kb["id"])["status"] == "completed"
        registry.provider.script = script(
            {
                "SQLite answered: no such column": "SELECT SUM(revenue) AS total_revenue FROM sales",
                "You turn questions": "SELECT SUM(income) AS total_revenue FROM sales",
                "Calculated from": "The total revenue over all cities was $4,500.50 [S1].",
            }
        )
        events = chat(client, kb["id"], question)
        done = events[-1]
        source = done["citations"][0]
        assert source["file"] == "sales.csv" and source["calculated"] and "| 4500.5 |" in source["text"]
        assert done["outcome"] == "answered" and done["verify"] == "pass" and done["claims"][0]["backed"]
        trace = client.get(f"/api/traces/{done['trace_id']}").json()
        assert "SUM(revenue)" in str(trace) and "calculated from sales.csv" in str(trace)

        registry.provider.script = script(
            {
                "You turn questions": "SELECT SUM(revenue) AS total_revenue FROM sales",
                "Calculated from": "The total revenue over all cities was $5,400.50 [S1].",
            }
        )
        assert chat(client, kb["id"], question)[-1]["verify"] == "fail"  # the model misquoted the figure

        registry.provider.script = script(
            {"You turn questions": "DROP TABLE sales", "SQLite answered": "DROP TABLE sales"}
        )
        done = chat(client, kb["id"], "How do I keep a compost heap from smelling?")[-1]
        assert not any(source["calculated"] for source in done["citations"])

        # An owner who excludes a passage must not find its rows in a total: the sheet is left out until restored.
        exclude = {"uri": "sales.csv", "ordinal": 0, "excluded": True}
        assert client.patch(f"/api/kbs/{kb['id']}/documents/chunks", json=exclude).is_success
        registry.provider.chat_calls.clear()
        chat(client, kb["id"], question)
        assert not any("You turn questions" in call[-1]["content"] for call in registry.provider.chat_calls)

        (corpus / "sales.csv").unlink()
        assert build(client, kb["id"])["status"] == "completed"
        registry.provider.chat_calls.clear()
        chat(client, kb["id"], question)
        assert not any(
            "sales" in call[-1]["content"] for call in registry.provider.chat_calls if "You turn" in str(call)
        )
        tables_dir = settings.state_dir / "tables"
        assert list(tables_dir.glob("*.db"))
        assert client.delete(f"/api/kbs/{kb['id']}").status_code == 204
        assert not list(tables_dir.glob("*.db"))


def test_chatbots_without_tables_or_with_it_off_make_no_extra_call(
    settings: Settings, registry: FakeRegistry, corpus: Path
) -> None:
    with TestClient(create_app(settings, providers=registry, in_process_worker=True)) as client:  # type: ignore[arg-type]
        plain = create_kb(client, corpus, name="plain")
        assert build(client, plain["id"])["status"] == "completed"
        chat(client, plain["id"], "How many bins does composting need?")
        (corpus / "sales.csv").write_text(SALES)
        off = create_kb(client, corpus, name="off", agent={"calculate": False})
        assert build(client, off["id"])["status"] == "completed"
        chat(client, off["id"], "What was the total revenue over all cities?")
        assert not any("You turn questions" in call[-1]["content"] for call in registry.provider.chat_calls)
