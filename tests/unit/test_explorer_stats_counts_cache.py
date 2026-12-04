"""The explorer stats-bar counts are cached so bursts cannot drain the DB pool."""

import threading

import pytest

from backend.protocol_rpc.explorer import queries


@pytest.fixture(autouse=True)
def _clean_cache(monkeypatch):
    queries.reset_stats_counts_cache()
    monkeypatch.setattr(queries, "_STATS_COUNTS_TTL_SECONDS", 60.0)
    yield
    queries.reset_stats_counts_cache()


class _Clock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now


@pytest.fixture
def clock(monkeypatch):
    clock = _Clock()
    monkeypatch.setattr(queries.time, "monotonic", clock.monotonic)
    return clock


def _counter(monkeypatch, values):
    calls = []

    def fake(session):
        calls.append(session)
        return dict(values[min(len(calls), len(values)) - 1])

    monkeypatch.setattr(queries, "get_stats_counts", fake)
    return calls


def test_second_call_within_ttl_does_not_query(monkeypatch, clock):
    calls = _counter(monkeypatch, [{"totalTransactions": 1}])

    assert queries.get_stats_counts_cached("s1") == {"totalTransactions": 1}
    clock.now += 59
    assert queries.get_stats_counts_cached("s2") == {"totalTransactions": 1}

    assert calls == ["s1"]


def test_refreshes_after_ttl(monkeypatch, clock):
    calls = _counter(monkeypatch, [{"totalTransactions": 1}, {"totalTransactions": 2}])

    queries.get_stats_counts_cached("s1")
    clock.now += 60
    assert queries.get_stats_counts_cached("s2") == {"totalTransactions": 2}

    assert calls == ["s1", "s2"]


def test_callers_cannot_change_the_cached_value(monkeypatch, clock):
    _counter(monkeypatch, [{"totalTransactions": 1}])

    queries.get_stats_counts_cached("s1")["totalTransactions"] = 99

    assert queries.get_stats_counts_cached("s2") == {"totalTransactions": 1}


def test_failed_refresh_keeps_old_value_and_retries(monkeypatch, clock):
    _counter(monkeypatch, [{"totalTransactions": 1}])
    queries.get_stats_counts_cached("s1")
    clock.now += 60

    def boom(session):
        raise RuntimeError("db down")

    monkeypatch.setattr(queries, "get_stats_counts", boom)
    with pytest.raises(RuntimeError):
        queries.get_stats_counts_cached("s2")

    calls = _counter(monkeypatch, [{"totalTransactions": 2}])
    assert queries.get_stats_counts_cached("s3") == {"totalTransactions": 2}
    assert calls == ["s3"]


def test_stale_value_is_served_while_another_caller_refreshes(monkeypatch, clock):
    _counter(monkeypatch, [{"totalTransactions": 1}])
    queries.get_stats_counts_cached("s1")
    clock.now += 60

    started = threading.Event()
    release = threading.Event()

    def slow(session):
        started.set()
        assert release.wait(5)
        return {"totalTransactions": 2}

    monkeypatch.setattr(queries, "get_stats_counts", slow)
    result = {}
    refresher = threading.Thread(
        target=lambda: result.update(queries.get_stats_counts_cached("s2"))
    )
    refresher.start()
    try:
        assert started.wait(5)
        assert queries.get_stats_counts_cached("s3") == {"totalTransactions": 1}
    finally:
        release.set()
        refresher.join(5)

    assert result == {"totalTransactions": 2}
    assert queries.get_stats_counts_cached("s4") == {"totalTransactions": 2}


def test_burst_before_first_value_runs_one_query(monkeypatch, clock):
    started = threading.Event()
    release = threading.Event()
    calls = []

    def slow(session):
        calls.append(session)
        started.set()
        assert release.wait(5)
        return {"totalTransactions": 7}

    monkeypatch.setattr(queries, "get_stats_counts", slow)
    results = []
    threads = [
        threading.Thread(
            target=lambda i=i: results.append(queries.get_stats_counts_cached(i))
        )
        for i in range(8)
    ]
    for thread in threads:
        thread.start()
    assert started.wait(5)
    release.set()
    for thread in threads:
        thread.join(5)

    assert len(calls) == 1
    assert results == [{"totalTransactions": 7}] * 8


def test_zero_ttl_disables_the_cache(monkeypatch, clock):
    monkeypatch.setattr(queries, "_STATS_COUNTS_TTL_SECONDS", 0.0)
    calls = _counter(monkeypatch, [{"totalTransactions": 1}, {"totalTransactions": 2}])

    queries.get_stats_counts_cached("s1")
    assert queries.get_stats_counts_cached("s2") == {"totalTransactions": 2}

    assert calls == ["s1", "s2"]
