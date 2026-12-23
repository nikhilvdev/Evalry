"""One-time SAML ids: the same contract in memory and in PostgreSQL, where it must also hold across API instances."""

from collections.abc import Iterator

import pytest

from evalry.api.core.saml import MemoryReplayCache, ReplayCache
from evalry.storage.pgstore import PostgresBackend, PostgresReplayCache
from tests.conftest import PgDb


@pytest.fixture(params=["memory", "postgres"])
def cache(request: pytest.FixtureRequest) -> Iterator[ReplayCache]:
    if request.param == "memory":
        yield MemoryReplayCache()
        return
    db: PgDb = request.getfixturevalue("pg_db")
    pg = PostgresBackend(db.app_dsn)
    try:
        yield PostgresReplayCache(pg)
    finally:
        pg.close()


def test_an_id_works_once_and_a_second_use_is_refused(cache: ReplayCache) -> None:
    assert cache.claim({"req:a": 200.0, "asr:b": 200.0}, now=100.0)
    assert not cache.claim({"req:a": 200.0}, now=101.0)
    assert not cache.claim({"asr:b": 200.0}, now=101.0)


def test_a_refused_claim_keeps_none_of_its_ids(cache: ReplayCache) -> None:
    assert cache.claim({"req:a": 200.0}, now=100.0)
    assert not cache.claim({"req:new": 200.0, "req:a": 200.0}, now=101.0)  # one is a replay, so none is kept
    assert cache.claim({"req:new": 200.0}, now=102.0)


def test_an_expired_id_is_forgotten(cache: ReplayCache) -> None:
    assert cache.claim({"req:a": 150.0}, now=100.0)
    assert cache.claim({"req:a": 400.0}, now=151.0)  # past its time: the table does not grow forever


def test_two_instances_sharing_a_database_cannot_both_accept_one_response(pg_db: PgDb) -> None:
    first, second = PostgresBackend(pg_db.app_dsn), PostgresBackend(pg_db.app_dsn)
    try:
        a, b = PostgresReplayCache(first), PostgresReplayCache(second)
        assert a.claim({"asr:x": 500.0}, now=100.0)
        assert not b.claim({"asr:x": 500.0}, now=100.0)
    finally:
        first.close()
        second.close()
