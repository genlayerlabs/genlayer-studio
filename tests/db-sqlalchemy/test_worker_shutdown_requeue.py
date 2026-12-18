"""
A transaction interrupted by a worker shutdown goes back to the queue.

Scale-down sends SIGTERM to workers that are mid-consensus. Before this, the
cancelled task only cleared its claim, leaving the transaction in COMMITTING
with no owner. Stale-claim recovery then reset it and charged a recovery
cycle, so a transaction that landed on three terminating pods in a row was
CANCELED without ever having failed.
"""

import asyncio
import os

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

os.environ.setdefault("VITE_FINALITY_WINDOW", "30")
os.environ.setdefault("VITE_FINALITY_WINDOW_APPEAL_FAILED_REDUCTION", "0.2")

from backend.consensus.history import APPEAL_RECOVERY_SNAPSHOT_KEY
from backend.consensus.worker import ConsensusWorker
from test_finalization_starvation import (  # noqa: F401 - fixtures
    _insert_tx,
    _setup_contract,
    session,
    worker,
)

HISTORY = {"current_monitoring": {"COMMITTING": 1796348955.19}}
AGREED = {"votes": {}, "leader_receipt": [{"vote": "agree"}]}


def _row(session: Session, tx_hash: str):
    session.expire_all()
    return session.execute(
        text(
            """
            SELECT status::text AS status, worker_id, blocked_at,
                   consensus_data, consensus_history, recovery_count
            FROM transactions WHERE hash = :hash
            """
        ),
        {"hash": tx_hash},
    ).one()


def _hash(byte: str) -> str:
    return "0x" + byte * 32


def test_requeue_returns_a_mid_consensus_transaction_to_pending(
    engine: Engine, worker: ConsensusWorker, session: Session
):
    _setup_contract(engine)
    _insert_tx(
        session,
        tx_hash=_hash("a1"),
        status="COMMITTING",
        nonce=0,
        consensus_history=HISTORY,
        blocked_at_offset_seconds=-60,
        worker_id=worker.worker_id,
        recovery_count=1,
    )

    assert worker.requeue_interrupted_transaction(session, _hash("a1")) is True

    row = _row(session, _hash("a1"))
    assert row.status == "PENDING"
    assert row.worker_id is None
    assert row.blocked_at is None
    assert row.consensus_history is None
    assert row.consensus_data is None
    # Being on a pod that was scaled down is not a failed attempt.
    assert row.recovery_count == 1


@pytest.mark.asyncio
async def test_requeued_transaction_is_not_charged_a_recovery_cycle_later(
    engine: Engine, worker: ConsensusWorker, session: Session
):
    _setup_contract(engine)
    _insert_tx(
        session,
        tx_hash=_hash("a2"),
        status="COMMITTING",
        nonce=0,
        consensus_history=HISTORY,
        blocked_at_offset_seconds=-60,
        created_at_offset_seconds=-900,  # older than the 5 min orphan timeout
        worker_id=worker.worker_id,
    )
    worker.requeue_interrupted_transaction(session, _hash("a2"))

    recovered = await worker.recover_stuck_transactions(session)

    assert recovered == 0
    assert _row(session, _hash("a2")).recovery_count == 0


def test_requeue_keeps_an_agreed_result_awaiting_finalization(
    engine: Engine, worker: ConsensusWorker, session: Session
):
    _setup_contract(engine)
    _insert_tx(
        session,
        tx_hash=_hash("a3"),
        status="ACCEPTED",
        nonce=0,
        consensus_data=AGREED,
        blocked_at_offset_seconds=-60,
        worker_id=worker.worker_id,
    )

    assert worker.requeue_interrupted_transaction(session, _hash("a3")) is False

    row = _row(session, _hash("a3"))
    assert row.status == "ACCEPTED"
    assert row.consensus_data == AGREED
    assert row.worker_id == worker.worker_id


def test_requeue_leaves_another_workers_claim_alone(
    engine: Engine, worker: ConsensusWorker, session: Session
):
    _setup_contract(engine)
    _insert_tx(
        session,
        tx_hash=_hash("a4"),
        status="PROPOSING",
        nonce=0,
        consensus_history=HISTORY,
        blocked_at_offset_seconds=-60,
        worker_id="some-other-worker",
    )

    assert worker.requeue_interrupted_transaction(session, _hash("a4")) is False

    row = _row(session, _hash("a4"))
    assert row.status == "PROPOSING"
    assert row.worker_id == "some-other-worker"
    assert row.consensus_history == HISTORY


def test_requeue_does_not_erase_an_admitted_appeal(
    engine: Engine, worker: ConsensusWorker, session: Session
):
    _setup_contract(engine)
    _insert_tx(
        session,
        tx_hash=_hash("a5"),
        status="COMMITTING",
        nonce=0,
        consensus_history=HISTORY,
        blocked_at_offset_seconds=-60,
        worker_id=worker.worker_id,
        data={"calldata": "test", APPEAL_RECOVERY_SNAPSHOT_KEY: {"status": "ACCEPTED"}},
    )

    assert worker.requeue_interrupted_transaction(session, _hash("a5")) is False

    row = _row(session, _hash("a5"))
    assert row.status == "COMMITTING"
    assert row.consensus_history == HISTORY


@pytest.mark.asyncio
async def test_cancelled_processing_requeues_instead_of_orphaning(
    engine: Engine, worker: ConsensusWorker, session: Session
):
    _setup_contract(engine)
    _insert_tx(
        session,
        tx_hash=_hash("a6"),
        status="COMMITTING",
        nonce=0,
        consensus_history=HISTORY,
        blocked_at_offset_seconds=-60,
        worker_id=worker.worker_id,
        recovery_count=2,
    )
    started = asyncio.Event()

    async def process():
        with worker.get_session() as task_session:
            async with worker._transaction_context(
                _hash("a6"), {"hash": _hash("a6"), "data": {}}, task_session
            ):
                started.set()
                await asyncio.sleep(3600)

    task = asyncio.create_task(process())
    await started.wait()
    worker.stop()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    row = _row(session, _hash("a6"))
    assert row.status == "PENDING"
    assert row.worker_id is None
    assert row.blocked_at is None
    # At 2 of 3 cycles, one more charge would have cancelled it.
    assert row.recovery_count == 2
    assert _hash("a6") not in worker.current_transactions


@pytest.mark.asyncio
async def test_snapshot_release_requeues_so_an_aborted_restore_costs_no_recovery_cycle(
    engine: Engine, worker: ConsensusWorker, session: Session
):
    """release_in_flight() interrupts work on purpose. If the restore then
    aborts, the transaction must be immediately retryable (PENDING) and keep
    its recovery budget instead of waiting for stale-claim recovery to charge
    a cycle."""
    _setup_contract(engine)
    _insert_tx(
        session,
        tx_hash=_hash("a8"),
        status="COMMITTING",
        nonce=0,
        consensus_history=HISTORY,
        blocked_at_offset_seconds=-60,
        worker_id=worker.worker_id,
        recovery_count=2,
    )
    started = asyncio.Event()

    async def process():
        with worker.get_session() as task_session:
            async with worker._transaction_context(
                _hash("a8"), {"hash": _hash("a8"), "data": {}}, task_session
            ):
                started.set()
                await asyncio.sleep(3600)

    task = asyncio.create_task(process())
    worker._active_tasks.add(task)
    await started.wait()

    await worker.release_in_flight()  # the restore is then aborted

    row = _row(session, _hash("a8"))
    assert row.status == "PENDING"
    assert row.worker_id is None
    assert row.blocked_at is None
    assert row.recovery_count == 2
    assert worker.running  # the worker itself keeps running


def test_release_owned_claims_gives_up_everything_the_worker_holds(
    engine: Engine, worker: ConsensusWorker, session: Session
):
    _setup_contract(engine)
    _insert_tx(
        session,
        tx_hash=_hash("b1"),
        status="PROPOSING",
        nonce=0,
        consensus_history=HISTORY,
        blocked_at_offset_seconds=-5,
        worker_id=worker.worker_id,
        recovery_count=1,
    )
    _insert_tx(
        session,
        tx_hash=_hash("b2"),
        status="ACCEPTED",
        nonce=1,
        consensus_data=AGREED,
        blocked_at_offset_seconds=-5,
        worker_id=worker.worker_id,
    )
    _insert_tx(
        session,
        tx_hash=_hash("b3"),
        status="COMMITTING",
        nonce=2,
        consensus_history=HISTORY,
        blocked_at_offset_seconds=-5,
        worker_id="some-other-worker",
    )

    given_up = worker.release_owned_claims(session)

    assert sorted(given_up) == [_hash("b1"), _hash("b2")]
    mid_consensus = _row(session, _hash("b1"))
    assert mid_consensus.status == "PENDING"
    assert mid_consensus.worker_id is None
    assert mid_consensus.blocked_at is None
    assert mid_consensus.recovery_count == 1
    agreed = _row(session, _hash("b2"))
    assert agreed.status == "ACCEPTED"
    assert agreed.consensus_data == AGREED
    assert agreed.worker_id is None
    assert agreed.blocked_at is None
    other = _row(session, _hash("b3"))
    assert other.status == "COMMITTING"
    assert other.worker_id == "some-other-worker"
    assert other.consensus_history == HISTORY


def test_release_owned_claims_with_nothing_held_is_a_no_op(
    engine: Engine, worker: ConsensusWorker, session: Session
):
    _setup_contract(engine)

    assert worker.release_owned_claims(session) == []


@pytest.mark.asyncio
async def test_cancellation_outside_shutdown_only_releases_the_claim(
    engine: Engine, worker: ConsensusWorker, session: Session
):
    _setup_contract(engine)
    _insert_tx(
        session,
        tx_hash=_hash("a7"),
        status="COMMITTING",
        nonce=0,
        consensus_history=HISTORY,
        blocked_at_offset_seconds=-60,
        worker_id=worker.worker_id,
    )
    started = asyncio.Event()

    async def process():
        with worker.get_session() as task_session:
            async with worker._transaction_context(
                _hash("a7"), {"hash": _hash("a7"), "data": {}}, task_session
            ):
                started.set()
                await asyncio.sleep(3600)

    task = asyncio.create_task(process())
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    # Left for stale-claim recovery, which charges a cycle: a transaction that
    # cancels itself must not loop forever.
    row = _row(session, _hash("a7"))
    assert row.status == "COMMITTING"
    assert row.worker_id is None
    assert row.consensus_history == HISTORY
