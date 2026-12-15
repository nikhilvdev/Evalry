import sqlite3
import threading
from pathlib import Path

import pytest

from evalry.storage.sqlite import SQLiteBackend
from tests.helpers.records import decision, run


@pytest.fixture
def db(tmp_path: Path) -> SQLiteBackend:
    return SQLiteBackend(tmp_path / "evalry.db")


def test_records_round_trip_exactly(db: SQLiteBackend) -> None:
    original = run()
    assert db.put_run("acme", "app", original) and db.get_run("acme", "app", "r1") == original
    assert db.put_decision("acme", "app", decision())
    assert not db.put_run("acme", "app", original) and not db.put_decision("acme", "app", decision())
    assert db.get_run("globex", "app", "r1") is None and db.get_decision("globex", "app", "d1") is None


def test_state_survives_reopening_the_file(tmp_path: Path) -> None:
    path = tmp_path / "evalry.db"
    first = SQLiteBackend(path)
    first.create_tenant("acme", "alice")
    first.create_project("acme", "app")
    first.put_run("acme", "app", run())
    first.close()
    second = SQLiteBackend(path)
    assert second.is_tenant_admin("acme", "alice") and second.project_exists("acme", "app")
    assert second.get_run("acme", "app", "r1") == run()


def test_list_order_matches_the_in_memory_backend(db: SQLiteBackend) -> None:
    ids = ["b", "B", "a", "Z", "_x", "é", "10", "9"]
    for i in ids:
        db.put_run("acme", "app", run(i))
    assert db.list_runs("acme", "app") == sorted(ids)


def test_records_cannot_be_rewritten_or_deleted_even_with_direct_sql(tmp_path: Path) -> None:
    path = tmp_path / "evalry.db"
    SQLiteBackend(path).put_run("acme", "app", run())
    raw = sqlite3.connect(path)
    with pytest.raises(sqlite3.DatabaseError, match="immutable"):
        raw.execute("UPDATE records SET body = '{}'")
    with pytest.raises(sqlite3.DatabaseError, match="immutable"):
        raw.execute("DELETE FROM records")


def test_only_one_of_many_concurrent_writers_wins(db: SQLiteBackend) -> None:
    results: list[bool] = []
    lock = threading.Lock()

    def attempt() -> None:
        won = db.put_run("acme", "app", run("race"))
        with lock:
            results.append(won)

    threads = [threading.Thread(target=attempt) for _ in range(12)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert results.count(True) == 1 and len(results) == 12


def test_membership_upsert_and_remove(db: SQLiteBackend) -> None:
    db.set_member("acme", "app", "dana", 2)
    db.set_member("acme", "app", "dana", 3)  # changing a role replaces it
    assert db.member_role("acme", "app", "dana") == 3 and db.member_role("globex", "app", "dana") is None
    assert db.remove_member("acme", "app", "dana") == 3 and db.remove_member("acme", "app", "dana") is None


def test_a_tenant_and_a_project_can_each_be_created_once(db: SQLiteBackend) -> None:
    assert db.create_tenant("acme", "alice") and not db.create_tenant("acme", "bob")
    assert db.create_project("acme", "app") and not db.create_project("acme", "app")
    assert db.is_tenant_admin("acme", "alice") and not db.is_tenant_admin("acme", "bob")
