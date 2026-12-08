"""
A transaction settled by the leader-crash cap gives up its claim.

After three GenVM hard crashes the worker settles the transaction as ACCEPTED
with a synthetic error receipt. It used to keep its claim on the row, so no
worker could finalize it, or anything queued behind it on the same contract,
until stale-claim recovery cleared the claim 30 minutes later.
"""

import os
import time
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.orm import Session

os.environ.setdefault("VITE_FINALITY_WINDOW", "30")
os.environ.setdefault("VITE_FINALITY_WINDOW_APPEAL_FAILED_REDUCTION", "0.2")

from backend.consensus.worker import ConsensusWorker
from backend.node.genvm.error_codes import GenVMInternalError
from test_finalization_starvation import (  # noqa: F401 - fixtures
    _insert_tx,
    _setup_contract,
    session,
    worker,
)

TX_HASH = "0x" + "c7" * 32


def _hard_crash() -> GenVMInternalError:
    return GenVMInternalError(
        message="GenVM internal error",
        error_code=None,
        causes=[],
        is_fatal=False,
        is_leader=True,
        ctx=None,
        detail="sending request to module",
    )


async def _crash_until_capped(worker: ConsensusWorker) -> bool:
    worker._max_leader_crash_retries = 3
    capped = False
    with patch(
        "backend.consensus.base.ConsensusAlgorithm.dispatch_transaction_status_update",
        new_callable=AsyncMock,
    ):
        for _ in range(3):
            capped = await worker._handle_leader_crash_retry(
                TX_HASH, "transaction", _hard_crash()
            )
    return capped


@pytest.mark.asyncio
async def test_crash_cap_settles_the_transaction_without_a_claim(
    engine: Engine, worker: ConsensusWorker, session: Session
):
    _setup_contract(engine)
    _insert_tx(
        session,
        tx_hash=TX_HASH,
        status="PROPOSING",
        nonce=0,
        blocked_at_offset_seconds=-5,
        worker_id=worker.worker_id,
    )
    session.commit()

    assert await _crash_until_capped(worker) is True

    session.expire_all()
    row = session.execute(
        text(
            "SELECT status::text AS status, worker_id, blocked_at "
            "FROM transactions WHERE hash = :hash"
        ),
        {"hash": TX_HASH},
    ).one()
    assert row.status == "ACCEPTED"
    assert row.worker_id is None
    assert row.blocked_at is None


@pytest.mark.asyncio
async def test_crash_capped_transaction_is_finalizable_once_its_window_closes(
    engine: Engine, worker: ConsensusWorker, session: Session
):
    _setup_contract(engine)
    _insert_tx(
        session,
        tx_hash=TX_HASH,
        status="PROPOSING",
        nonce=0,
        blocked_at_offset_seconds=-5,
        worker_id=worker.worker_id,
    )
    session.commit()

    assert await _crash_until_capped(worker) is True

    # Close the finality window without waiting for it.
    session.execute(
        text(
            "UPDATE transactions SET timestamp_awaiting_finalization = :ts "
            "WHERE hash = :hash"
        ),
        {"ts": int(time.time()) - 600, "hash": TX_HASH},
    )
    session.commit()

    claimed = await worker.claim_next_finalization(session)

    assert claimed is not None
    assert claimed["hash"] == TX_HASH
