"""Exercise the real admission context and scrape handlers with a stub DB."""

import asyncio
from contextlib import AsyncExitStack
from unittest.mock import MagicMock

import pytest
from prometheus_client.parser import text_string_to_metric_families

from backend.database_handler import session_factory
from backend.protocol_rpc import endpoints, health
from backend.protocol_rpc.exceptions import JSONRPCError


@pytest.fixture
def database(monkeypatch):
    manager = MagicMock()
    conn = manager.engine.connect.return_value.__enter__.return_value
    conn.execute.return_value.fetchone.return_value = (2, 1)
    monkeypatch.setattr(session_factory, "get_database_manager", lambda: manager)
    return conn


async def scrape(handler=health.rpc_metrics):
    response = await handler()
    assert response.status_code == 200
    samples = [
        sample
        for family in text_string_to_metric_families(response.body.decode())
        for sample in family.samples
    ]
    assert all(not sample.labels for sample in samples)
    return {sample.name: sample.value for sample in samples}


@pytest.mark.asyncio
async def test_worker_metrics_stay_on_the_database_endpoint(database):
    assert await scrape(health.metrics) == {
        "genlayer_needed_workers": 4,
        "genlayer_occupied_contracts": 2,
        "genlayer_runnable_contracts": 1,
    }


@pytest.mark.asyncio
async def test_scrape_counts_only_full_slots():
    initial = await scrape()
    assert initial["genlayer_rpc_genvm_capacity"] == endpoints._GENVM_CONCURRENCY
    assert initial["genlayer_rpc_genvm_in_flight"] == 0
    before = initial["genlayer_rpc_genvm_rejected_total"]

    async with AsyncExitStack() as stack:
        for _ in range(endpoints._GENVM_CONCURRENCY):
            await stack.enter_async_context(
                endpoints._admit_genvm_call("gen_call", None)
            )
        with pytest.raises(JSONRPCError) as err:
            async with endpoints._admit_genvm_call("sim_call", None):
                pytest.fail("A saturated semaphore admitted an extra call")
        assert err.value.code == -32006
        full = await scrape()
        assert (
            full["genlayer_rpc_genvm_in_flight"]
            == initial["genlayer_rpc_genvm_capacity"]
        )
        assert full["genlayer_rpc_genvm_rejected_total"] == before + 1

    after = await scrape()
    assert after["genlayer_rpc_genvm_in_flight"] == 0
    assert after["genlayer_rpc_genvm_rejected_total"] == before + 1


@pytest.mark.asyncio
async def test_cancellation_and_execution_error_release_slots():
    before = await scrape()
    entered = asyncio.Event()

    async def hold():
        async with endpoints._admit_genvm_call("eth_call", None):
            entered.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(hold())
    try:
        await asyncio.wait_for(entered.wait(), timeout=2)
        assert (await scrape())["genlayer_rpc_genvm_in_flight"] == 1
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    with pytest.raises(RuntimeError):
        async with endpoints._admit_genvm_call("gen_call", None):
            raise RuntimeError("execution failed")
    assert await scrape() == before


@pytest.mark.asyncio
async def test_slot_metrics_survive_a_database_failure(database):
    database.execute.side_effect = RuntimeError("DB unavailable")
    assert (await health.metrics()).status_code == 500

    database.execute.reset_mock()
    async with endpoints._admit_genvm_call("gen_call", None):
        assert (await scrape())["genlayer_rpc_genvm_in_flight"] == 1
    database.execute.assert_not_called()
