"""What only PostgreSQL has to prove. The rest of the suite runs on it too, when RAG_TEST_DATABASE_URL is set."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

from ragkit import backup
from ragkit.config import KnowledgeBaseConfig
from ragkit.settings import Settings
from ragkit.storage import Database, open_database


@pytest.fixture
def shared(settings: Settings) -> Settings:
    if not settings.database_url:
        pytest.skip("needs RAG_TEST_DATABASE_URL")
    return settings


def together(count: int, work: Callable[[int], object]) -> list[object]:
    start = threading.Barrier(count)

    def run(number: int) -> object:
        start.wait()
        return work(number)

    with ThreadPoolExecutor(count) as pool:
        return list(pool.map(run, range(count)))


def test_a_sqlite_install_moves_over_with_a_backup_and_back(shared: Settings, tmp_path: Path) -> None:
    single = shared.model_copy(update={"database_url": None, "state_dir": tmp_path / "one-machine"})
    old = open_database(single)
    kb_id = old.create_kb("Handbook", KnowledgeBaseConfig())
    old.create_user("ada@example.com", "owner", "Ada", password_hash="x")
    runs = [old.add_eval_run(kb_id, {"version": 1, "score": n}, "by hand")["id"] for n in range(3)]
    for turn in range(3):
        old.add_turn(f"{kb_id}:s", f"q{turn}", "a", keep=9)
    old.save_chunk_edit(kb_id, "a.md", "hash", 0, "100% of it?", False, "original")
    old.close()
    upload = single.uploads_dir / kb_id / "a.md"
    upload.parent.mkdir(parents=True)
    upload.write_text("Leave is 25 days.")

    left_over = open_database(shared)
    left_over.create_kb("Replaced by the restore", KnowledgeBaseConfig())
    left_over.close()
    backup.restore(shared, backup.backup(single, tmp_path / "one.tar.gz"))
    moved = open_database(shared)
    assert [kb["name"] for kb in moved.list_kbs()] == ["Handbook"]
    assert [user["email"] for user in moved.list_users()] == ["ada@example.com"]
    assert [question for question, _ in moved.turns(f"{kb_id}:s", 9, since=0)] == ["q0", "q1", "q2"]
    assert moved.chunk_edits(kb_id, "a.md", "hash")[0]["text"] == "100% of it?"
    assert (shared.uploads_dir / kb_id / "a.md").read_text() == "Leave is 25 days."
    newest = moved.add_eval_run(kb_id, {"version": 1, "score": 9}, "by hand")["id"]
    assert newest > max(runs)  # counting goes on where the old database stopped
    moved.close()

    backup.restore(single, backup.backup(shared, tmp_path / "two.tar.gz"))
    returned = open_database(single)
    assert type(returned) is Database and len(returned.list_eval_runs(kb_id)) == 4
    assert returned.get_config(kb_id)[1] == KnowledgeBaseConfig()


def test_a_failed_restore_changes_nothing(shared: Settings, tmp_path: Path) -> None:
    db = open_database(shared)
    db.create_kb("Safe", KnowledgeBaseConfig())
    source = Database(tmp_path / "bad.db")
    source.create_kb("New", KnowledgeBaseConfig())
    source._conn.execute("ALTER TABLE users ADD COLUMN surprise TEXT")
    source.create_user("a@b.c", "viewer")
    source.close()
    with pytest.raises(Exception, match="surprise"):
        db.load_copy(tmp_path / "bad.db")  # type: ignore[attr-defined]
    assert [kb["name"] for kb in db.list_kbs()] == ["Safe"]


def test_machines_starting_together_and_sharing_work(shared: Settings) -> None:
    machines = together(4, lambda _: open_database(shared))  # each creates the tables if they are missing
    first = machines[0]
    assert isinstance(first, Database)
    jobs = {first.create_job(first.create_kb(f"kb{n}", KnowledgeBaseConfig()), 1, ["parse"]) for n in range(6)}
    claimed = together(12, lambda n: machines[n % 4].claim_job())  # type: ignore[attr-defined]
    taken = [job["id"] for job in claimed if job]  # type: ignore[index]
    assert sorted(taken) == sorted(jobs)  # every build once, by one worker
    allowed = together(12, lambda n: machines[n % 4].rate_allow("visitor", 5, 60))  # type: ignore[attr-defined]
    assert sum(map(bool, allowed)) == 5


def test_it_carries_on_after_the_database_restarts(shared: Settings) -> None:
    import psycopg

    db = open_database(shared)
    db.create_kb("Still here", KnowledgeBaseConfig())
    with psycopg.connect(shared.database_url or "", autocommit=True) as admin:
        name = admin.info.get_parameters()["application_name"]
        query = (
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE application_name = %s "
            "AND pid <> pg_backend_pid()"
        )
        assert admin.execute(query, (name,)).fetchall()
    time.sleep(0.2)
    assert [kb["name"] for kb in db.list_kbs()] == ["Still here"]
    db.create_kb("And writing", KnowledgeBaseConfig())


def test_a_slow_reader_does_not_hold_up_others(shared: Settings) -> None:
    db = open_database(shared)
    entered, leave = threading.Event(), threading.Event()

    def busy() -> None:
        with db.transaction():
            entered.set()
            leave.wait(10)

    thread = threading.Thread(target=busy)
    thread.start()
    try:
        assert entered.wait(5)
        started = time.monotonic()
        assert db.list_kbs() == []
        assert time.monotonic() - started < 2
    finally:
        leave.set()
        thread.join()
