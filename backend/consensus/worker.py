# backend/consensus/worker.py

import os
import asyncio
import contextvars
import json
import time
import uuid
from contextlib import asynccontextmanager
from typing import Callable, Optional, Any, Sequence
from sqlalchemy.orm import Session
from sqlalchemy import text, bindparam

from backend.database_handler.models import Transactions, TransactionStatus
from backend.database_handler.transactions_processor import TransactionsProcessor
from backend.database_handler.accounts_manager import AccountsManager
from backend.database_handler.errors import ContractNotFoundError
from backend.domain.types import Transaction
from backend.node.genvm.error_codes import GenVMInternalError
from backend.node.types import ExecutionResultStatus
from backend.consensus.base import (
    ConsensusAlgorithm,
    InternalMessageEmissionError,
    NoValidatorsAvailableError,
    TransactionContext,
    resolve_finalization_state,
    upgrade_code_slot,
)
from backend.consensus.history import APPEAL_RECOVERY_SNAPSHOT_KEY
from backend.consensus.errors import FinalizationStateError
from backend.protocol_rpc.fees import acceptance_dispatch_pending
from backend.consensus import worker_control

# Alias for use in context manager (avoids circular import issues)
_NoValidatorsError = NoValidatorsAvailableError
from backend.protocol_rpc.message_handler.base import MessageHandler
from backend.protocol_rpc.message_handler.types import (
    transaction_appeal_updated_event,
)
from backend.rollup.consensus_service import ConsensusService
import backend.validators as validators
from loguru import logger
from backend.node.base import Manager as GenVMManager
from backend.services.usage_metrics_service import UsageMetricsService

# GenVM-module error causes that are reported as fatal but are transient in
# Studio: validator changes stop+restart the llm module, so a leader run
# claimed inside that window can race the provider-table rebuild and get
# NO_PROVIDER_FOR_PROMPT for its own node address. These must not trip the
# stop-the-worker circuit breaker (see _transaction_context).
_TRANSIENT_LEADER_FATAL_CAUSES = frozenset({"NO_PROVIDER_FOR_PROMPT"})


UPGRADE_CLOSE_KEY = "upgrade_close"


class _UpgradeDeferred(Exception):
    """Same-contract work may still be running; try the upgrade again later."""


class _UpgradeRejected(Exception):
    """The upgrade can never apply; cancel it with this receipt data."""

    def __init__(self, consensus_data: dict):
        super().__init__(consensus_data.get("error"))
        self.consensus_data = consensus_data


def _upgrade_failed(error: str, **details: Any) -> dict:
    return {"upgrade_result": "failed", "error": error, **details}


def _acceptance_dispatch_pending(transaction_data: dict[str, Any]) -> bool:
    data = transaction_data.get("data")
    if not isinstance(data, dict):
        return False
    accounting = data.get("fee_accounting")
    if not isinstance(accounting, dict):
        return False
    return acceptance_dispatch_pending(accounting)


# ---------------------------------------------------------------------------
# Claim column manifest
#
# Single source of truth for what a claim query RETURNs and what the rebuilt
# transaction dict contains. Both the RETURNING clause and the row->dict
# conversion are generated from these tuples, so the two can never drift
# apart. Drift is exactly what caused the contract-state wipe fixed in
# PR #1724: claim_next_appeal's hand-written RETURNING list omitted
# contract_snapshot/consensus_history and Transaction.from_dict silently
# defaulted them, so a successful validator appeal "restored" the contract
# state to {}.
#
# Entries are (sql_column, dict_key). dict_key differs from the column name
# only for triggered_by_hash, which Transaction.from_dict consumes as
# "triggered_by".
# ---------------------------------------------------------------------------
_TX_CLAIM_BASE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("hash", "hash"),
    ("from_address", "from_address"),
    ("to_address", "to_address"),
    ("data", "data"),
    ("value", "value"),
    ("type", "type"),
    ("nonce", "nonce"),
    ("gaslimit", "gaslimit"),
    ("r", "r"),
    ("s", "s"),
    ("v", "v"),
    ("leader_only", "leader_only"),
    ("execution_mode", "execution_mode"),
    # Carried because the emission path clamps every triggered child to its
    # parent's funded rotation schedule. Omitting it made
    # Transaction.from_dict default the field to None, so each child insert
    # raised TypeError and the parent retried until it was cancelled.
    ("config_rotation_rounds", "config_rotation_rounds"),
    ("sim_config", "sim_config"),
    ("status", "status"),
    ("consensus_data", "consensus_data"),
    ("input_data", "input_data"),
    ("created_at", "created_at"),
    ("blocked_at", "blocked_at"),
    ("triggered_by_hash", "triggered_by"),
)

# Stored per-transaction state. Heavy: contract_snapshot has been observed at
# tens of MB, so only claims whose downstream consumes it include this group.
# Appeals restore the contract's accepted state from it. Pending rebuilds its
# snapshot; finalization separately reads only the saved post-state. Both
# persist consensus_history through DB-side jsonb merges, so they omit it
# deliberately (see _TX_CLAIM_OMISSIONS in the manifest tests).
_TX_STATE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("contract_snapshot", "contract_snapshot"),
    ("consensus_history", "consensus_history"),
)

_TX_APPEAL_COLUMNS: tuple[tuple[str, str], ...] = (
    ("appealed", "appealed"),
    ("appeal_failed", "appeal_failed"),
    ("timestamp_appeal", "timestamp_appeal"),
    ("appeal_undetermined", "appeal_undetermined"),
    ("appeal_leader_timeout", "appeal_leader_timeout"),
    ("appeal_validators_timeout", "appeal_validators_timeout"),
)

_TX_FINALIZATION_COLUMNS: tuple[tuple[str, str], ...] = (
    ("timestamp_awaiting_finalization", "timestamp_awaiting_finalization"),
    ("appeal_failed", "appeal_failed"),
)


def _tx_returning_clause(*column_groups: tuple[tuple[str, str], ...]) -> str:
    """Render a RETURNING column list from manifest groups."""
    columns = [col for group in column_groups for col, _ in group]
    return ", ".join(f"transactions.{col}" for col in columns)


def _tx_row_to_dict(row: Any, *column_groups: tuple[tuple[str, str], ...]) -> dict:
    """Build the claimed-transaction dict from the same manifest groups that
    generated the query's RETURNING clause."""
    return {key: getattr(row, col) for group in column_groups for col, key in group}


class ConsensusWorker:
    """
    Worker class for distributed consensus processing.
    Each worker claims transactions from the database and processes them independently.
    This reuses the exec_transaction logic from ConsensusAlgorithm.
    """

    MAX_GENERIC_ERROR_RETRIES = 3
    MAX_LEADER_CRASH_RETRIES = 3
    MAX_RECOVERY_CYCLES = 3

    def __init__(
        self,
        get_session: Callable[[], Session],
        msg_handler: MessageHandler,
        consensus_service: ConsensusService,
        validators_manager: validators.Manager,
        genvm_manager: GenVMManager,
        worker_id: str = None,
        poll_interval: int = 5,
        transaction_timeout_minutes: int = 20,
        should_shutdown: Optional[Callable[[], bool]] = None,
    ):
        """
        Initialize the consensus worker.

        Args:
            get_session: Function to get a database session
            msg_handler: Message handler for events
            consensus_service: Consensus service for rollup interaction
            validators_manager: Validators manager
            worker_id: Unique identifier for this worker (auto-generated if not provided)
            poll_interval: Seconds to wait between polls when no work available
            transaction_timeout_minutes: Minutes before a stuck transaction is recovered
            should_shutdown: Callback that returns True if worker should stop claiming new work
        """
        self.worker_id = worker_id or f"worker-{uuid.uuid4().hex[:8]}"
        self.get_session = get_session
        self.msg_handler = msg_handler
        self.consensus_service = consensus_service
        self.validators_manager = validators_manager
        self.poll_interval = poll_interval
        self.transaction_timeout_minutes = transaction_timeout_minutes
        self.running = True

        # Parallel transaction processing configuration
        self.max_parallel_txs: int = self._parse_max_parallel_txs()
        self.current_transactions: dict[str, dict] = (
            {}
        )  # Track currently processing transactions by hash
        self._active_tasks: set[asyncio.Task] = set()  # Track active processing tasks
        # > 0 while release_in_flight() is cancelling/cleaning up work. No new
        # claims are made meanwhile — even if the restore gate has already
        # been released (RPC timed out) — so the final sweep can only ever
        # touch claims that existed before the release started.
        self._releases_in_progress = 0
        # Tasks cancelled by release_in_flight(); they stay marked until they
        # finish, however long their cleanup takes.
        self._release_cancelled_tasks: set[asyncio.Task] = set()
        # Bound on waiting for cancelled tasks to finish their cleanup.
        self.release_timeout_seconds = worker_control.DEFAULT_RELEASE_TIMEOUT_SECONDS

        # Callback for graceful shutdown during K8s scale-down
        self.should_shutdown = should_shutdown

        now_monotonic = time.monotonic()
        self._query_log_interval = 60.0  # seconds
        self._query_log_state = {
            "appeal": {
                "label": "Appeal claim",
                "last_log": now_monotonic,
                "polls": 0,
            },
            "finalization": {
                "label": "Finalization claim",
                "last_log": now_monotonic,
                "polls": 0,
            },
            "transaction": {
                "label": "Transaction claim",
                "last_log": now_monotonic,
                "polls": 0,
            },
        }

        # Create a ConsensusAlgorithm instance to reuse its exec_transaction method
        self.consensus_algorithm = ConsensusAlgorithm(
            get_session,
            msg_handler,
            consensus_service,
            validators_manager,
            genvm_manager,
        )

        # Track retry counts for transactions that failed due to no validators
        # Key: transaction_hash, Value: {"count": int, "last_attempt": float}
        self._no_validators_retries: dict[str, dict] = {}
        self._max_no_validators_retries = int(
            os.environ.get("NO_VALIDATORS_MAX_RETRIES", "5")
        )
        self._no_validators_base_backoff = float(
            os.environ.get("NO_VALIDATORS_BASE_BACKOFF_SECONDS", "30")
        )

        # Track retry counts for transactions that failed due to generic errors
        # Key: transaction_hash, Value: {"count": int, "last_attempt": float, "last_error": str}
        self._generic_error_retries: dict[str, dict] = {}
        self._generic_error_base_backoff = float(
            os.environ.get("GENERIC_ERROR_BASE_BACKOFF_SECONDS", "10")
        )

        # Track retry counts for transactions hitting non-classifiable GenVM crashes
        # (WASM host-side traps before Lua can produce a structured error).
        # Counter is in-memory; survives the lifetime of one worker pod only.
        # Key: transaction_hash, Value: {"count": int, "last_attempt": float}
        self._leader_crash_retries: dict[str, dict] = {}
        self._max_leader_crash_retries = int(
            os.environ.get(
                "LEADER_CRASH_MAX_RETRIES", str(self.MAX_LEADER_CRASH_RETRIES)
            )
        )

        # Cap on how many times recover_stuck_transactions will reset the
        # same tx. Past this threshold, the tx is escalated to CANCELED so
        # the per-contract queue can advance past a poisoned head.
        self._max_recovery_cycles = int(
            os.environ.get("RECOVERY_MAX_CYCLES", str(self.MAX_RECOVERY_CYCLES))
        )

        # Multiplier (× finality_window_time) past which a finalization-eligible
        # tx is considered "stuck" and worth a warning log. Default 10× catches
        # genuine starvation while ignoring routine waiting.
        self._stuck_finalization_window_multiplier = int(
            os.environ.get("STUCK_FINALIZATION_WINDOW_MULTIPLIER", "10")
        )

        # Initialize usage metrics service for reporting transaction metrics
        self.usage_metrics_service = UsageMetricsService()

    def _parse_max_parallel_txs(self) -> int:
        """
        Parse MAX_PARALLEL_TXS_PER_WORKER from environment with validation.

        Returns:
            Parsed value (minimum 1) or default of 1 on invalid input.
        """
        default_value = 1
        env_value = os.environ.get("MAX_PARALLEL_TXS_PER_WORKER")

        if env_value is None:
            return default_value

        try:
            parsed = int(env_value)
        except (ValueError, TypeError):
            logger.warning(
                f"[Worker {self.worker_id}] Invalid MAX_PARALLEL_TXS_PER_WORKER value "
                f"'{env_value}', using default {default_value}"
            )
            return default_value

        if parsed < 1:
            logger.warning(
                f"[Worker {self.worker_id}] MAX_PARALLEL_TXS_PER_WORKER must be >= 1, "
                f"got {parsed}, using minimum value 1"
            )
            return 1

        return parsed

    async def claim_next_finalization(
        self, session: Session, exclude_hashes: Sequence[str] = ()
    ) -> Optional[dict]:
        """
        Claim the next transaction that needs finalization (appeal window expired).

        Args:
            session: Database session
            exclude_hashes: Hashes in retry backoff; their contracts are skipped
                so another contract's head can be claimed instead.

        Returns:
            Transaction data dict if claimed, None otherwise
        """
        # Ordering invariant: a tx can only be claimed for finalization
        # once every OLDER tx on the same contract has reached a terminal
        # state ({FINALIZED, CANCELED}). Otherwise a younger tx could
        # finalize before its predecessor — e.g. tx N+1 ACCEPTED finalizes
        # while N is still stuck in COMMITTING, locking in state changes
        # out of causal order. Made head-of-queue per contract; the
        # cascade is automatic — when N finalizes, N+1 becomes eligible
        # on the next claim cycle.
        #
        # Eligibility also accepts NULL timestamp_awaiting_finalization
        # rows past STRANDED_TX_AFTER_SECONDS. Pre-fix code paths (e.g.
        # the May 2026 insufficient-balance SEND short-circuit) could
        # set a finalization-eligible status without stamping the
        # timestamp, leaving the row invisible to this query forever.
        # The defensive branch drains them naturally without backfill.
        STRANDED_TX_AFTER_SECONDS = int(
            os.environ.get("FINALIZATION_STRANDED_TX_AFTER_SECONDS", "600")
        )
        # Query for transactions that are ready for finalization
        # They must be in ACCEPTED/UNDETERMINED/TIMEOUT states and appeal window must have passed
        start_time = time.perf_counter()
        query = text(
            f"""
            WITH locked_finalizations AS (
                SELECT t.*
                FROM transactions t
                WHERE t.status IN ('ACCEPTED', 'UNDETERMINED', 'LEADER_TIMEOUT', 'VALIDATORS_TIMEOUT')
                    AND t.appealed = false
                    AND (
                        -- Repair an acceptance-phase helper emission before
                        -- the appeal deadline; finalization must not be the
                        -- first later opportunity to deliver accepted children.
                        (t.data->'fee_accounting'->'active_message_generation'
                            ->>'acceptanceDispatchRequired' = 'true'
                         AND COALESCE(
                            t.data->'fee_accounting'->'active_message_generation'
                                ->>'acceptanceDispatched',
                            'false'
                         ) != 'true')
                        OR
                        -- Normal: timestamp set and finality window elapsed
                        (t.timestamp_awaiting_finalization IS NOT NULL
                         AND (
                            t.execution_mode IN ('LEADER_ONLY', 'LEADER_SELF_VALIDATOR')
                            OR (
                                EXTRACT(EPOCH FROM NOW()) >= COALESCE(
                                    NULLIF(t.consensus_history->'latestDecision'->>'appealDeadline', '')::double precision,
                                    t.timestamp_awaiting_finalization
                                        + COALESCE(t.appeal_processing_time, 0)
                                        + :finality_window_seconds * POWER(
                                            1 - :appeal_failed_reduction,
                                            COALESCE(t.appeal_failed, 0)
                                        )
                                )
                            )
                         ))
                        OR
                        -- Defensive: timestamp NULL + row past stranded threshold
                        (t.timestamp_awaiting_finalization IS NULL
                         AND t.created_at < NOW() - make_interval(secs => :stranded_threshold_seconds))
                    )
                    AND (t.blocked_at IS NULL
                         OR t.blocked_at < NOW() - CAST(:timeout AS INTERVAL))
                    AND NOT EXISTS (
                        -- Ordering invariant: no older non-terminal tx on the same contract
                        SELECT 1 FROM transactions earlier
                        WHERE earlier.to_address IS NOT DISTINCT FROM t.to_address
                            AND earlier.queue_order < t.queue_order
                            AND earlier.status NOT IN ('FINALIZED', 'CANCELED')
                            AND earlier.hash != t.hash
                    )
                    AND NOT EXISTS (
                        -- A backed-off tx holds back itself and every younger tx on its contract
                        SELECT 1 FROM transactions backed_off
                        WHERE backed_off.hash = ANY(CAST(:backoff_hashes AS text[]))
                            AND backed_off.to_address IS NOT DISTINCT FROM t.to_address
                            AND backed_off.queue_order <= t.queue_order
                            -- Stale entries for already-terminal txs must not block
                            AND backed_off.status NOT IN ('FINALIZED', 'CANCELED')
                    )
                    AND NOT EXISTS (
                        -- Ensure no other transaction for same contract is being processed
                        SELECT 1 FROM transactions t2
                        WHERE t2.to_address IS NOT DISTINCT FROM t.to_address
                            AND t2.blocked_at IS NOT NULL
                            AND t2.hash != t.hash
                            AND (
                                t2.status NOT IN ('FINALIZED', 'CANCELED')
                                OR t2.blocked_at > NOW() - CAST(:timeout AS INTERVAL)
                            )
                    )
                    AND pg_try_advisory_xact_lock(hashtext(COALESCE(t.to_address, t.hash)))
                ORDER BY t.queue_order ASC
                FOR UPDATE SKIP LOCKED
            ),
            ready_for_finalization AS (
                SELECT *, ROW_NUMBER() OVER (
                    PARTITION BY to_address
                    ORDER BY queue_order ASC
                ) as rn
                FROM locked_finalizations
            ),
            single_finalization AS (
                -- FIXED: Limit update to exactly ONE transaction
                SELECT *
                FROM ready_for_finalization
                WHERE rn = 1
                ORDER BY queue_order ASC
                LIMIT 1
            )
            UPDATE transactions
            SET blocked_at = NOW(),
                worker_id = :worker_id
            FROM single_finalization
            WHERE transactions.hash = single_finalization.hash
            RETURNING {_tx_returning_clause(_TX_CLAIM_BASE_COLUMNS, _TX_FINALIZATION_COLUMNS)};
        """
        )

        result = session.execute(
            query,
            {
                "worker_id": self.worker_id,
                "timeout": f"{self.transaction_timeout_minutes} minutes",
                "finality_window_seconds": self.consensus_algorithm.finality_window_time,
                "appeal_failed_reduction": self.consensus_algorithm.finality_window_appeal_failed_reduction,
                "stranded_threshold_seconds": STRANDED_TX_AFTER_SECONDS,
                "backoff_hashes": list(exclude_hashes),
            },
        ).first()
        duration = time.perf_counter() - start_time
        self._log_query_result("finalization", result, duration)

        if result:
            logger.debug(
                f"[Worker {self.worker_id}] Claimed next finalization result {result.hash}"
            )
            session.commit()
            return _tx_row_to_dict(
                result, _TX_CLAIM_BASE_COLUMNS, _TX_FINALIZATION_COLUMNS
            )

        return None

    async def claim_next_appeal(self, session: Session) -> Optional[dict]:
        """
        Claim the next available appealed transaction for processing.
        Uses FOR UPDATE SKIP LOCKED to ensure only one worker claims an appeal.

        Returns:
            Transaction data dict if claimed, None otherwise
        """
        # Query to atomically claim an appealed transaction
        start_time = time.perf_counter()
        query = text(
            f"""
            WITH locked_appeals AS (
                SELECT t.hash, t.to_address, t.queue_order
                FROM transactions t
                WHERE t.appealed = true
                    AND t.status IN ('ACCEPTED', 'UNDETERMINED', 'LEADER_TIMEOUT', 'VALIDATORS_TIMEOUT')
                    AND (t.blocked_at IS NULL
                         OR t.blocked_at < NOW() - CAST(:timeout AS INTERVAL))
                    AND NOT EXISTS (
                        -- An ancestor appeal can rewind every newer attempt on
                        -- the recipient. Never overlap it with any descendant
                        -- worker: otherwise that worker can publish ballots or
                        -- effects from the state generation being invalidated.
                        SELECT 1 FROM transactions t2
                        WHERE t2.to_address IS NOT DISTINCT FROM t.to_address
                            AND t2.blocked_at IS NOT NULL
                            AND t2.hash != t.hash
                            AND (
                                t2.status NOT IN ('FINALIZED', 'CANCELED')
                                OR t2.blocked_at > NOW() - CAST(:timeout AS INTERVAL)
                            )
                    )
                    AND pg_try_advisory_xact_lock(hashtext(COALESCE(t.to_address, t.hash)))
                ORDER BY t.queue_order ASC
                FOR UPDATE SKIP LOCKED
            ),
            available_appeals AS (
                SELECT *, ROW_NUMBER() OVER (
                    PARTITION BY to_address
                    ORDER BY queue_order ASC
                ) as rn
                FROM locked_appeals
            ),
            single_appeal AS (
                -- FIXED: Limit update to exactly ONE transaction
                SELECT *
                FROM available_appeals
                WHERE rn = 1
                ORDER BY queue_order ASC
                LIMIT 1
            )
            UPDATE transactions
            SET blocked_at = NOW(),
                worker_id = :worker_id
            FROM single_appeal
            WHERE transactions.hash = single_appeal.hash
            RETURNING {_tx_returning_clause(_TX_CLAIM_BASE_COLUMNS, _TX_STATE_COLUMNS, _TX_APPEAL_COLUMNS)};
        """
        )

        result = session.execute(
            query,
            {
                "worker_id": self.worker_id,
                "timeout": f"{self.transaction_timeout_minutes} minutes",
            },
        ).first()
        duration = time.perf_counter() - start_time
        self._log_query_result("appeal", result, duration)

        if result:
            session.commit()
            return _tx_row_to_dict(
                result, _TX_CLAIM_BASE_COLUMNS, _TX_STATE_COLUMNS, _TX_APPEAL_COLUMNS
            )

        return None

    async def claim_next_transaction(self, session: Session) -> Optional[dict]:
        """
        Claim the next available transaction for processing.
        Uses FOR UPDATE SKIP LOCKED to ensure only one worker claims a transaction.

        Returns:
            Transaction data dict if claimed, None otherwise
        """
        # Query to atomically claim a transaction
        # Ensures only one transaction per contract is processed at a time
        start_time = time.perf_counter()
        query = text(
            f"""
            WITH candidate_transactions AS (
                SELECT t.hash, t.to_address, t.type, t.queue_order, t.recovery_count
                FROM transactions t
                WHERE t.status IN ('PENDING', 'ACTIVATED')
                    AND (t.blocked_at IS NULL
                         OR t.blocked_at < NOW() - CAST(:timeout AS INTERVAL))
                    AND NOT EXISTS (
                        -- Ensure no other transaction for same contract is being processed
                        SELECT 1 FROM transactions t2
                        WHERE t2.to_address IS NOT DISTINCT FROM t.to_address
                            AND t2.blocked_at IS NOT NULL
                            AND t2.blocked_at > NOW() - CAST(:timeout AS INTERVAL)
                            AND t2.hash != t.hash
                    )
                    -- Defer to eligible finalizations on the same contract.
                    -- Both this query and claim_next_finalization gate on the
                    -- same per-contract serialization (NOT EXISTS + advisory
                    -- lock). With continuous PENDING inflow, claim_next_transaction
                    -- can keep winning the slot and starve finalization for days.
                    -- This clause makes PENDING/ACTIVATED claims defer when an
                    -- ACCEPTED-class tx for the same contract is past its
                    -- finality window — letting finalization drain the queue.
                    -- Only older finalizations can preempt this candidate:
                    -- claim_next_finalization will not claim a younger tx while
                    -- this candidate is still non-terminal, so deferring here
                    -- would deadlock the contract head.
                    AND NOT EXISTS (
                        SELECT 1 FROM transactions t3
                        WHERE t3.to_address IS NOT DISTINCT FROM t.to_address
                            AND t3.queue_order < t.queue_order
                            AND t3.status IN ('ACCEPTED', 'UNDETERMINED', 'LEADER_TIMEOUT', 'VALIDATORS_TIMEOUT')
                            AND t3.appealed = false
                            AND (
                                (t3.data->'fee_accounting'->'active_message_generation'
                                    ->>'acceptanceDispatchRequired' = 'true'
                                 AND COALESCE(
                                    t3.data->'fee_accounting'->'active_message_generation'
                                        ->>'acceptanceDispatched',
                                    'false'
                                 ) != 'true')
                                OR (
                                    t3.timestamp_awaiting_finalization IS NOT NULL
                                    AND (
                                        t3.execution_mode IN ('LEADER_ONLY', 'LEADER_SELF_VALIDATOR')
                                        OR EXTRACT(EPOCH FROM NOW()) >= COALESCE(
                                            NULLIF(t3.consensus_history->'latestDecision'->>'appealDeadline', '')::double precision,
                                            t3.timestamp_awaiting_finalization
                                                + COALESCE(t3.appeal_processing_time, 0)
                                                + :finality_window_seconds * POWER(
                                                    1 - :appeal_failed_reduction,
                                                    COALESCE(t3.appeal_failed, 0)
                                                )
                                        )
                                    )
                                )
                            )
                            AND (t3.blocked_at IS NULL
                                 OR t3.blocked_at < NOW() - CAST(:timeout AS INTERVAL))
                    )
                    -- Atomic per-contract lock to close TOCTOU window in NOT EXISTS.
                    -- Under READ COMMITTED, two workers can both pass NOT EXISTS before
                    -- either commits blocked_at. This advisory lock prevents that race.
                    -- COALESCE handles NULL to_address (e.g. burn transactions) by
                    -- falling back to the tx hash, giving each such tx its own lock.
                    AND pg_try_advisory_xact_lock(hashtext(COALESCE(t.to_address, t.hash)))
                ORDER BY CASE WHEN t.type = 3 THEN 0 ELSE 1 END,
                         t.queue_order ASC
                FOR UPDATE SKIP LOCKED
            ),
            oldest_per_contract AS (
                SELECT *, ROW_NUMBER() OVER (
                    PARTITION BY to_address
                    ORDER BY CASE WHEN type = 3 THEN 0 ELSE 1 END,
                             queue_order ASC
                ) as rn
                FROM candidate_transactions
            ),
            single_transaction AS (
                -- Select only ONE transaction (oldest across all contracts)
                -- Prefer transactions that have not already needed recovery, so
                -- one repeatedly reset poison tx does not monopolize all workers.
                -- Upgrade transactions (type=3) are prioritized ahead of regular
                -- txs within each recovery class.
                SELECT *
                FROM oldest_per_contract
                WHERE rn = 1
                ORDER BY CASE WHEN recovery_count > 0 THEN 1 ELSE 0 END,
                         CASE WHEN type = 3 THEN 0 ELSE 1 END,
                         queue_order ASC
                LIMIT 1
            )
            UPDATE transactions
            SET blocked_at = NOW(),
                worker_id = :worker_id
            FROM single_transaction
            WHERE transactions.hash = single_transaction.hash
            RETURNING {_tx_returning_clause(_TX_CLAIM_BASE_COLUMNS)};
        """
        )

        result = session.execute(
            query,
            {
                "worker_id": self.worker_id,
                "timeout": f"{self.transaction_timeout_minutes} minutes",
                "finality_window_seconds": self.consensus_algorithm.finality_window_time,
                "appeal_failed_reduction": self.consensus_algorithm.finality_window_appeal_failed_reduction,
            },
        ).first()
        duration = time.perf_counter() - start_time
        self._log_query_result("transaction", result, duration)

        if result:
            logger.debug(f"[Worker {self.worker_id}] Claimed transaction {result.hash}")
            session.commit()
            return _tx_row_to_dict(result, _TX_CLAIM_BASE_COLUMNS)

        return None

    def release_transaction(self, session: Session, transaction_hash: str):
        """
        Release a transaction by clearing its blocked_at and worker_id.

        Args:
            session: Database session (should be a fresh, valid session)
            transaction_hash: Hash of the transaction to release
        """
        update_query = text(
            """
            UPDATE transactions
            SET blocked_at = NULL,
                worker_id = NULL
            WHERE hash = :hash
              AND worker_id = :worker_id
            RETURNING hash, status, blocked_at, worker_id
        """
        )

        try:

            result = session.execute(
                update_query,
                {"hash": transaction_hash, "worker_id": self.worker_id},
            )
            row = result.first()
            session.commit()

            if row:
                logger.debug(
                    f"[Worker {self.worker_id}] Released transaction {transaction_hash} (status: {row.status})"
                )
            else:
                logger.warning(
                    f"[Worker {self.worker_id}] Transaction {transaction_hash} not found or owned by another worker when releasing"
                )
        except Exception as e:
            logger.error(
                f"[Worker {self.worker_id}] Failed to release transaction {transaction_hash}: {e}",
                exc_info=True,
            )
            try:
                session.rollback()
            except Exception as rollback_error:
                logger.error(
                    f"[Worker {self.worker_id}] Rollback failed while releasing {transaction_hash}: {rollback_error}",
                    exc_info=True,
                )
            raise

    def requeue_interrupted_transaction(
        self, session: Session, transaction_hash: str
    ) -> bool:
        """Return a transaction this worker was still running to the queue.

        Used when the worker shuts down mid-consensus. The transaction goes
        back to PENDING with its partial consensus state cleared, as
        stale-claim recovery would leave it, but ``recovery_count`` is not
        incremented: a pod being scaled down says nothing about whether the
        transaction can complete.

        Only transactions that are mid-consensus and owned by this worker are
        touched. Agreed results awaiting finalization and admitted appeals
        keep their state; the caller releases those claims as usual.

        Returns:
            True if the transaction was requeued.
        """
        row = session.execute(
            text(
                """
                UPDATE transactions
                SET blocked_at = NULL,
                    worker_id = NULL,
                    consensus_data = NULL,
                    consensus_history = NULL,
                    status = 'PENDING'
                WHERE hash = :hash
                  AND worker_id = :worker_id
                  AND status IN :consensus_statuses
                  AND NOT (data ? :appeal_snapshot_key)
                RETURNING hash
                """
            ).bindparams(bindparam("consensus_statuses", expanding=True)),
            {
                "hash": transaction_hash,
                "worker_id": self.worker_id,
                "consensus_statuses": list(self._CONSENSUS_RECOVERABLE_STATUSES),
                "appeal_snapshot_key": APPEAL_RECOVERY_SNAPSHOT_KEY,
            },
        ).first()
        session.commit()
        return row is not None

    def _is_stopping(self) -> bool:
        """True once the worker was told to stop (preStop hook or signal)."""
        return not self.running or bool(self.should_shutdown and self.should_shutdown())

    def _requeue_interrupted_transaction(self, transaction_hash: str) -> bool:
        """Requeue with a fresh session; never raises (runs while unwinding)."""
        try:
            with self.get_session() as requeue_session:
                requeued = self.requeue_interrupted_transaction(
                    requeue_session, transaction_hash
                )
        except Exception as requeue_error:
            logger.error(
                f"[Worker {self.worker_id}] Failed to requeue interrupted "
                f"transaction {transaction_hash}: {requeue_error}",
                exc_info=True,
            )
            return False
        if requeued:
            logger.info(
                f"[Worker {self.worker_id}] Requeued transaction "
                f"{transaction_hash} interrupted by shutdown"
            )
        return requeued

    def release_owned_claims(self, session: Session) -> list[str]:
        """Give up every claim this worker still holds in the database.

        Shutdown safety net for claims that no running task will release, for
        example a transaction claimed just before the worker stopped whose
        task never started. Mid-consensus transactions are requeued; anything
        else only has its claim cleared so its state survives.

        Call it only once every processing task has stopped: a live task could
        otherwise keep writing to a transaction another worker has picked up.

        Both statements filter on ``blocked_at IS NOT NULL`` so they read the
        partial index over active claims instead of the whole table.

        Returns:
            Hashes of the transactions whose claim was given up.
        """
        requeued = session.execute(
            text(
                """
                UPDATE transactions
                SET blocked_at = NULL,
                    worker_id = NULL,
                    consensus_data = NULL,
                    consensus_history = NULL,
                    status = 'PENDING'
                WHERE worker_id = :worker_id
                  AND blocked_at IS NOT NULL
                  AND status IN :consensus_statuses
                  AND NOT (data ? :appeal_snapshot_key)
                RETURNING hash
                """
            ).bindparams(bindparam("consensus_statuses", expanding=True)),
            {
                "worker_id": self.worker_id,
                "consensus_statuses": list(self._CONSENSUS_RECOVERABLE_STATUSES),
                "appeal_snapshot_key": APPEAL_RECOVERY_SNAPSHOT_KEY,
            },
        ).fetchall()
        released = session.execute(
            text(
                """
                UPDATE transactions
                SET blocked_at = NULL,
                    worker_id = NULL
                WHERE worker_id = :worker_id
                  AND blocked_at IS NOT NULL
                RETURNING hash
                """
            ),
            {"worker_id": self.worker_id},
        ).fetchall()
        session.commit()
        return [row.hash for row in requeued] + [row.hash for row in released]

    def reset_transaction(self, session: Session, transaction_hash: str):
        """
        Fully reset a transaction back to PENDING status after a GenVM internal error.

        This clears all processing state so the transaction can be picked up and
        reprocessed from scratch by another worker.

        Args:
            session: Database session (should be a fresh, valid session)
            transaction_hash: Hash of the transaction to reset
        """
        update_query = text(
            """
            WITH target AS (
                SELECT hash, recovery_count
                FROM transactions
                WHERE hash = :hash
                  AND worker_id = :worker_id
                FOR UPDATE
            )
            UPDATE transactions
            SET blocked_at = NULL,
                worker_id = NULL,
                consensus_history = NULL,
                recovery_count = target.recovery_count + 1,
                status = CASE
                    WHEN target.recovery_count + 1 >= :max_recovery_cycles
                    THEN 'CANCELED'::transaction_status
                    ELSE 'PENDING'::transaction_status
                END,
                consensus_data = CASE
                    WHEN target.recovery_count + 1 >= :max_recovery_cycles
                    THEN jsonb_build_object(
                        'error', 'max_recovery_cycles_exceeded',
                        'recovery_count', target.recovery_count + 1,
                        'max_recovery_exhausted_at',
                        EXTRACT(EPOCH FROM NOW())::bigint
                    )
                    ELSE NULL
                END
            FROM target
            WHERE transactions.hash = target.hash
            RETURNING transactions.hash, transactions.status, transactions.blocked_at,
                      transactions.worker_id, transactions.recovery_count
        """
        )

        try:
            result = session.execute(
                update_query,
                {
                    "hash": transaction_hash,
                    "worker_id": self.worker_id,
                    "max_recovery_cycles": self._max_recovery_cycles,
                },
            )
            row = result.first()
            session.commit()

            if row:
                if row.status == TransactionStatus.CANCELED.value:
                    logger.error(
                        f"[Worker {self.worker_id}] Canceled transaction {transaction_hash} "
                        f"after {row.recovery_count} GenVM reset cycles"
                    )
                else:
                    logger.info(
                        f"[Worker {self.worker_id}] Reset transaction {transaction_hash} "
                        f"to PENDING after GenVM internal error "
                        f"(cycle {row.recovery_count}/{self._max_recovery_cycles})"
                    )
            else:
                logger.warning(
                    f"[Worker {self.worker_id}] Transaction {transaction_hash} not found or owned by another worker when resetting"
                )
        except Exception as e:
            logger.error(
                f"[Worker {self.worker_id}] Failed to reset transaction {transaction_hash}: {e}",
                exc_info=True,
            )
            try:
                session.rollback()
            except Exception as rollback_error:
                logger.error(
                    f"[Worker {self.worker_id}] Rollback failed while resetting {transaction_hash}: {rollback_error}",
                    exc_info=True,
                )
            raise

    def release_all_claims(self, session: Session) -> int:
        """Clear blocked_at/worker_id on every transaction claimed by this worker."""
        result = session.execute(
            text(
                """
                UPDATE transactions
                SET blocked_at = NULL,
                    worker_id = NULL
                WHERE worker_id = :worker_id
                RETURNING hash
            """
            ),
            {"worker_id": self.worker_id},
        )
        released = len(result.fetchall())
        session.commit()
        return released

    async def release_in_flight(self):
        """
        Drop in-flight work and release its claims.

        Called before the database is rewritten under the worker (snapshot
        restore). In-flight processing tasks are cancelled so they don't
        write stale results on top of the new state; their claims are
        cleared so the RPC can see the worker has let go.

        Claims by other workers are blocked by the restore gate (see
        worker_control). This worker additionally stops claiming until its
        own cleanup has finished: cleanup can outlast the RPC's timeout, and
        claims made after the gate reopens must not be swept below.
        """
        # Set before the first await: no claim can slip in after this point.
        self._releases_in_progress += 1
        try:
            await self._release_in_flight()
        finally:
            self._releases_in_progress -= 1

    @property
    def is_releasing(self) -> bool:
        """True while in-flight work is being cancelled and released."""
        return self._releases_in_progress > 0

    async def _release_in_flight(self):
        tasks = [t for t in self._active_tasks if not t.done()]
        logger.info(
            f"[Worker {self.worker_id}] Releasing in-flight work; "
            f"cancelling {len(tasks)} task(s)"
        )
        for task in tasks:
            # Remember, per task, that the restore interrupted it on purpose:
            # its cleanup may finish after this release has returned (bounded
            # wait below), when ``is_releasing`` is already false.
            self._release_cancelled_tasks.add(task)
            task.add_done_callback(self._release_cancelled_tasks.discard)
            task.cancel()
        # Drop them from the active set right away so run() never sees them.
        self._active_tasks.difference_update(tasks)
        stuck: list[asyncio.Task] = []
        if tasks:
            # Shielded so a timeout doesn't cancel the tasks' cleanup again.
            gathered = asyncio.gather(*tasks, return_exceptions=True)
            try:
                await asyncio.wait_for(
                    asyncio.shield(gathered), self.release_timeout_seconds
                )
            except asyncio.TimeoutError:
                stuck = [t for t in tasks if not t.done()]
                logger.error(
                    f"[Worker {self.worker_id}] {len(stuck)} cancelled task(s) did "
                    f"not finish within {self.release_timeout_seconds}s; resuming, they "
                    f"keep their claims and slots: "
                    f"{[t.get_name() for t in stuck]}"
                )
                # Still running: keep counting them against capacity.
                self._active_tasks.update(stuck)

        # In-memory per-transaction state refers to the old database contents.
        self.current_transactions.clear()
        self._no_validators_retries.clear()
        self._generic_error_retries.clear()
        self._leader_crash_retries.clear()

        # A stuck task still holds its claim and may still write: leave the
        # claims in place so the restore refuses to run under it.
        if stuck:
            return

        # Cancelled tasks release their own claim; sweep anything left over
        # (e.g. a task cancelled before it started running).
        try:
            with self.get_session() as session:
                released = self.release_all_claims(session)
            if released:
                logger.info(
                    f"[Worker {self.worker_id}] Released {released} remaining claim(s)"
                )
        except Exception as e:
            logger.error(
                f"[Worker {self.worker_id}] Failed to release claims: {e}",
                exc_info=True,
            )

    async def handle_control_event(self, event_data: dict):
        """Dispatch an event received on the worker control channel."""

        event = event_data.get("event")
        if event == worker_control.RELEASE_IN_FLIGHT_EVENT:
            await self.release_in_flight()
        else:
            logger.warning(
                f"[Worker {self.worker_id}] Unknown worker control event: {event}"
            )

    @asynccontextmanager
    async def _transaction_context(
        self,
        tx_hash: str,
        tx_data: dict,
        session: Session,
        tx_type: str = "transaction",
    ):
        """
        Async context manager for transaction processing with unified exception handling.

        Handles:
        - Tracking current transactions for health monitoring
        - GenVMInternalError with transaction reset and optional worker stop
        - ContractNotFoundError (re-raised for specific handling by caller)
        - Generic exceptions with rollback
        - Cleanup (release or reset based on error type)

        Args:
            tx_hash: Transaction hash
            tx_data: Transaction data dictionary
            session: Database session
            tx_type: Type of transaction for logging ("transaction", "finalization", "appeal")

        Yields:
            Control to the processing logic
        """
        transaction_reset = False
        raw_transaction_data = tx_data.get("data")
        protected_appeal_work = tx_type == "appeal" or (
            isinstance(raw_transaction_data, dict)
            and APPEAL_RECOVERY_SNAPSHOT_KEY in raw_transaction_data
        )
        try:
            # Track current transaction for health monitoring
            self.current_transactions[tx_hash] = {
                "hash": tx_hash,
                "blocked_at": tx_data.get("blocked_at"),
            }
            yield
        except GenVMInternalError as e:
            # Handle GenVM internal errors with specific recovery logic
            logger.error(
                f"[Worker {self.worker_id}] GenVM internal error during {tx_type} {tx_hash}: "
                f"code={e.error_code}, causes={e.causes}, is_fatal={e.is_fatal}, "
                f"is_leader={e.is_leader}, message={e}, detail={e.detail}, ctx={e.ctx}"
            )
            session.rollback()
            if protected_appeal_work:
                self._restore_admitted_appeal_for_retry(tx_hash)

            # A paid appeal is already bound to an agreed decision. Reusing the
            # ordinary transaction-reset path here would erase that decision and
            # its consensus history while leaving the admitted appeal custody in
            # ``transaction.data``. Preserve the appeal unchanged and release its
            # claim so another worker can retry it instead. This is the Studio
            # equivalent of an on-chain appeal call reverting before it mutates
            # the transaction.
            if protected_appeal_work:
                if e.is_leader is False:
                    logger.warning(
                        f"[Worker {self.worker_id}] GenVM internal error in appeal validator "
                        f"for {tx_hash}; preserving the admitted appeal for retry"
                    )
                elif e.is_fatal:
                    transient_causes = _TRANSIENT_LEADER_FATAL_CAUSES.intersection(
                        e.causes or []
                    )
                    if transient_causes:
                        await asyncio.sleep(
                            float(
                                os.environ.get("GENVM_TRANSIENT_FATAL_BACKOFF_S", "3")
                            )
                        )
                        logger.warning(
                            f"[Worker {self.worker_id}] Transient fatal GenVM error in appeal "
                            f"leader ({', '.join(sorted(transient_causes))}); preserving the "
                            f"admitted appeal and keeping the worker alive"
                        )
                    else:
                        logger.warning(
                            f"[Worker {self.worker_id}] Fatal GenVM error in appeal leader; "
                            f"preserving the admitted appeal for another worker and stopping "
                            f"this worker"
                        )
                        self.running = False
                else:
                    logger.warning(
                        f"[Worker {self.worker_id}] Retryable GenVM error in appeal leader for "
                        f"{tx_hash}; preserving the admitted appeal for retry"
                    )
                await self._handle_generic_error_retry(
                    tx_hash,
                    e,
                    cancel_on_exhaustion=False,
                )
            # Only reset an ordinary transaction for leader errors (or unknown
            # origin). Validator errors can be handled by the consensus
            # algorithm (continue with remaining validators).
            elif e.is_leader is False:
                # Validator error - don't reset, consensus will continue with remaining validators
                logger.warning(
                    f"[Worker {self.worker_id}] GenVM internal error in validator for {tx_hash}, "
                    f"consensus will continue with remaining validators"
                )
            else:
                # Leader error (or unknown origin).
                # First, cap retries for the non-classifiable "hard crash" class
                # (code=None + causes=[] with is_fatal=False): these are deterministic
                # WASM host-side traps that repeat indefinitely on the same input,
                # generating thousands of identical Sentry events. Finalize with an
                # error receipt instead, mirroring contract-raised-exception flow.
                is_hard_crash = e.error_code is None and not e.causes and not e.is_fatal
                cap_hit = False
                if is_hard_crash:
                    cap_hit = await self._handle_leader_crash_retry(tx_hash, tx_type, e)

                if cap_hit:
                    # The helper above settled the transaction as ACCEPTED with
                    # a synthetic error receipt and gave up the claim with it,
                    # so there is nothing left to release or reset.
                    transaction_reset = True
                else:
                    if e.is_fatal and _TRANSIENT_LEADER_FATAL_CAUSES.intersection(
                        e.causes or []
                    ):
                        # Hold the claim briefly before resetting so the retry
                        # doesn't burn through its recovery cycles inside the
                        # same llm-module restart window that caused the error
                        # (each validator change stops+starts the module; a
                        # burst of 5 creations churns for several seconds).
                        await asyncio.sleep(
                            float(
                                os.environ.get("GENVM_TRANSIENT_FATAL_BACKOFF_S", "3")
                            )
                        )
                    # Retryable leader error — reset for another worker to pick up.
                    try:
                        with self.get_session() as reset_session:
                            self.reset_transaction(reset_session, tx_hash)
                            transaction_reset = True
                    except Exception as reset_error:
                        logger.error(
                            f"[Worker {self.worker_id}] Failed to reset {tx_type} {tx_hash}: {reset_error}",
                            exc_info=True,
                        )

                    # For fatal leader errors, stop the worker to trigger K8s restart via health check
                    if e.is_fatal:
                        transient_causes = _TRANSIENT_LEADER_FATAL_CAUSES.intersection(
                            e.causes or []
                        )
                        if transient_causes:
                            # The module reports these as fatal, but in Studio
                            # they are transient config races: every validator
                            # change stops+restarts the llm module, and a run
                            # claimed inside that window can see a provider
                            # table that lacks the leader's address
                            # (NO_PROVIDER_FOR_PROMPT). The tx was already
                            # reset above with a bounded retry budget
                            # (recovery cycles escalate to CANCELED), so keep
                            # the worker alive instead of draining claim
                            # capacity — with all workers stopped the queue
                            # stalls silently.
                            logger.warning(
                                f"[Worker {self.worker_id}] Transient fatal GenVM error in leader "
                                f"({', '.join(sorted(transient_causes))}) - keeping worker alive. "
                                f"{tx_type.capitalize()} {tx_hash} was reset for retry."
                            )
                        else:
                            logger.warning(
                                f"[Worker {self.worker_id}] Fatal GenVM error in leader - stopping worker. "
                                f"{tx_type.capitalize()} {tx_hash} will be reset for another worker."
                            )
                            self.running = False
        except (ContractNotFoundError, _NoValidatorsError):
            # Re-raise for specific handling by caller
            raise
        except asyncio.CancelledError:
            # Shutdown cancels processing tasks. That work was interrupted, it
            # did not fail: put the transaction back in the queue now. A plain
            # release would leave it mid-consensus with no owner, and
            # stale-claim recovery would then reset it at the cost of one of
            # its recovery cycles. Any other cancellation keeps the old
            # behavior, so a transaction that cancels itself is still capped.
            # A snapshot restore releasing in-flight work is the same kind of
            # interruption: if the restore then aborts, the transaction must
            # be retryable at once without spending a recovery cycle.
            released_by_restore = (
                asyncio.current_task() in self._release_cancelled_tasks
            )
            if (
                self._is_stopping() or released_by_restore
            ) and not protected_appeal_work:
                transaction_reset = self._requeue_interrupted_transaction(tx_hash)
            raise
        except Exception as e:
            logger.exception(
                f"[Worker {self.worker_id}] Error processing {tx_type} {tx_hash}: {e}"
            )
            session.rollback()
            if protected_appeal_work:
                self._restore_admitted_appeal_for_retry(tx_hash)
            await self._handle_generic_error_retry(
                tx_hash,
                e,
                cancel_on_exhaustion=(
                    not protected_appeal_work
                    and not isinstance(
                        e, (InternalMessageEmissionError, FinalizationStateError)
                    )
                ),
            )
        finally:
            # Clear current transaction tracking
            self.current_transactions.pop(tx_hash, None)
            # Release the transaction if not already reset
            if not transaction_reset:
                try:
                    with self.get_session() as release_session:
                        self.release_transaction(release_session, tx_hash)
                except Exception as release_error:
                    logger.error(
                        f"[Worker {self.worker_id}] Failed to release {tx_type} {tx_hash}: {release_error}",
                        exc_info=True,
                    )

    def _restore_admitted_appeal_for_retry(self, tx_hash: str) -> bool:
        """Undo partial, independently committed appeal state transitions."""

        try:
            with self.get_session() as restore_session:
                restored = TransactionsProcessor(
                    restore_session
                ).restore_transaction_appeal_for_retry(tx_hash)
                if restored:
                    restore_session.commit()
                else:
                    restore_session.rollback()
                return restored
        except Exception as restore_error:
            logger.error(
                f"[Worker {self.worker_id}] Failed to restore admitted appeal "
                f"{tx_hash} for retry: {restore_error}",
                exc_info=True,
            )
            return False

    # Statuses where the consensus result has been agreed and the tx is
    # awaiting finalization. Recovery must NOT wipe consensus_data /
    # consensus_history for these — that state is what gets promoted to
    # FINALIZED. An orphaned finalization just needs blocked_at cleared
    # so another worker can resume.
    _FINALIZATION_ELIGIBLE_STATUSES = (
        "ACCEPTED",
        "UNDETERMINED",
        "LEADER_TIMEOUT",
        "VALIDATORS_TIMEOUT",
    )

    # Statuses where consensus is mid-flight. If a worker dies here,
    # full reset to PENDING is correct — consensus will re-run.
    _CONSENSUS_RECOVERABLE_STATUSES = (
        "PENDING",
        "ACTIVATED",
        "PROPOSING",
        "COMMITTING",
        "REVEALING",
    )

    async def recover_stuck_transactions(self, session: Session) -> int:
        """
        Recover transactions that have been stuck for too long.
        Resets them back to PENDING status and clears blocking fields.
        Also recovers orphaned transactions (in processing states but no worker).

        Per-tx recovery_count is incremented on each reset. Once a tx hits
        MAX_RECOVERY_CYCLES, it's escalated to CANCELED instead of another
        reset — otherwise a deterministically-poisoned tx keeps getting
        re-claimed and re-stuck, blocking the whole per-contract queue
        for that address.

        Returns:
            Number of transactions reset (escalations are logged but not
            counted as recoveries).
        """
        # Step 0: an interrupted paid appeal must resume from the exact agreed
        # decision captured at admission. Appeal state handlers commit their
        # progress incrementally, so an ordinary PENDING reset here would erase
        # the decision while leaving its bond custody behind.
        restore_appeals_query = text(
            """
            UPDATE transactions
            SET status = CAST(data->'appealRecoverySnapshot'->>'status' AS transaction_status),
                consensus_history = data->'appealRecoverySnapshot'->'consensusHistory',
                consensus_data = NULLIF(
                    data->'appealRecoverySnapshot'->'consensusData',
                    'null'::jsonb
                ),
                contract_snapshot = NULLIF(
                    data->'appealRecoverySnapshot'->'contractSnapshot',
                    'null'::jsonb
                ),
                appealed = TRUE,
                appeal_failed = COALESCE(
                    (data->'appealRecoverySnapshot'->>'appealFailed')::integer,
                    0
                ),
                appeal_undetermined = COALESCE(
                    (data->'appealRecoverySnapshot'->>'appealUndetermined')::boolean,
                    FALSE
                ),
                appeal_leader_timeout = COALESCE(
                    (data->'appealRecoverySnapshot'->>'appealLeaderTimeout')::boolean,
                    FALSE
                ),
                appeal_validators_timeout = COALESCE(
                    (data->'appealRecoverySnapshot'->>'appealValidatorsTimeout')::boolean,
                    FALSE
                ),
                appeal_processing_time = COALESCE(
                    (data->'appealRecoverySnapshot'->>'appealProcessingTime')::integer,
                    0
                ),
                rotation_count = COALESCE(
                    (data->'appealRecoverySnapshot'->>'rotationCount')::integer,
                    0
                ),
                leader_timeout_validators = NULLIF(
                    data->'appealRecoverySnapshot'->'leaderTimeoutValidators',
                    'null'::jsonb
                ),
                timestamp_awaiting_finalization = (
                    data->'appealRecoverySnapshot'->>'timestampAwaitingFinalization'
                )::bigint,
                timestamp_appeal = (
                    data->'appealRecoverySnapshot'->>'timestampAppeal'
                )::bigint,
                worker_id = NULL,
                blocked_at = NULL
            WHERE data ? 'appealRecoverySnapshot'
              AND status IN :consensus_statuses
              AND (
                  (
                   blocked_at IS NOT NULL
                   AND blocked_at < NOW() - CAST(:timeout AS INTERVAL)
                   AND COALESCE(
                       (
                           SELECT to_timestamp(MAX(progress.value::double precision))
                           FROM jsonb_each_text(
                               COALESCE(
                                   transactions.consensus_history->'current_monitoring',
                                   '{}'::jsonb
                               )
                           ) AS progress(key, value)
                           WHERE progress.value ~ '^[0-9]+(\\.[0-9]+)?$'
                       ),
                       blocked_at
                   ) < NOW() - CAST(:timeout AS INTERVAL)
                  )
                  OR
                  (blocked_at IS NULL
                   AND status IN ('PROPOSING', 'COMMITTING', 'REVEALING')
                   AND created_at < NOW() - CAST(:orphan_timeout AS INTERVAL))
              )
            RETURNING hash, status;
            """
        ).bindparams(bindparam("consensus_statuses", expanding=True))
        # Restore gate (re-checked per step: each commit ends the lock).
        if not worker_control.claim_gate_open(session):
            return 0

        restored_appeals = session.execute(
            restore_appeals_query,
            {
                "timeout": f"{self.transaction_timeout_minutes} minutes",
                "orphan_timeout": "5 minutes",
                "consensus_statuses": list(self._CONSENSUS_RECOVERABLE_STATUSES),
            },
        ).fetchall()
        if restored_appeals:
            session.commit()
            for row in restored_appeals:
                logger.info(
                    f"[Worker {self.worker_id}] Restored interrupted paid appeal "
                    f"{row.hash} to admitted status {row.status}"
                )

        # Step 1: escalate txs that have already hit the recovery limit.
        # These have been reset N times and keep getting stuck — cancel
        # them so the per-contract queue can drain.
        # Restricted to consensus-recoverable statuses: ACCEPTED-class txs
        # have agreed consensus and shouldn't be canceled by recovery
        # (Step 1b handles their orphan case via release-only).
        escalate_query = text(
            """
            UPDATE transactions
            SET status = 'CANCELED',
                worker_id = NULL,
                blocked_at = NULL,
                consensus_data = COALESCE(consensus_data, '{}'::jsonb)
                                 || jsonb_build_object(
                                    'error', 'max_recovery_cycles_exceeded',
                                    'recovery_count', recovery_count,
                                    'max_recovery_exhausted_at',
                                    EXTRACT(EPOCH FROM NOW())::bigint
                                 )
            WHERE recovery_count >= :max_cycles
              AND status IN :consensus_statuses
              AND NOT (data ? 'appealRecoverySnapshot')
              AND (
                  (
                   blocked_at IS NOT NULL
                   AND blocked_at < NOW() - CAST(:timeout AS INTERVAL)
                   -- blocked_at is a claim lease, not a heartbeat. Long
                   -- consensus attempts with rotations can exceed it while
                   -- still progressing, so require progress to be stale too.
                   AND COALESCE(
                       (
                           SELECT to_timestamp(MAX(progress.value::double precision))
                           FROM jsonb_each_text(
                               COALESCE(
                                   transactions.consensus_history->'current_monitoring',
                                   '{}'::jsonb
                               )
                           ) AS progress(key, value)
                           WHERE progress.value ~ '^[0-9]+(\\.[0-9]+)?$'
                       ),
                       blocked_at
                   ) < NOW() - CAST(:timeout AS INTERVAL)
                  )
                  OR
                  (blocked_at IS NULL
                   AND status IN ('PROPOSING', 'COMMITTING', 'REVEALING')
                   AND created_at < NOW() - CAST(:orphan_timeout AS INTERVAL))
              )
            RETURNING hash, recovery_count;
            """
        ).bindparams(bindparam("consensus_statuses", expanding=True))
        # Restore gate (re-checked per step: each commit ends the lock).
        if not worker_control.claim_gate_open(session):
            return 0

        escalated = session.execute(
            escalate_query,
            {
                "max_cycles": self._max_recovery_cycles,
                "timeout": f"{self.transaction_timeout_minutes} minutes",
                "orphan_timeout": "5 minutes",
                "consensus_statuses": list(self._CONSENSUS_RECOVERABLE_STATUSES),
            },
        ).fetchall()
        if escalated:
            session.commit()
            for row in escalated:
                logger.error(
                    f"[Worker {self.worker_id}] Transaction {row.hash} canceled "
                    f"after {row.recovery_count} recovery cycles (stuck repeatedly)"
                )

        # Step 1b: release orphaned finalization-eligible txs.
        # If a worker dies mid-finalization on an ACCEPTED-class tx, its
        # blocked_at goes stale. The tx has agreed consensus_data that
        # MUST survive — finalization will resume from it. Just clear
        # blocked_at + worker_id; do NOT wipe state or change status, do
        # NOT bump recovery_count (this isn't a consensus failure, just a
        # released claim).
        release_finalization_query = text(
            """
            UPDATE transactions
            SET blocked_at = NULL,
                worker_id = NULL
            WHERE blocked_at IS NOT NULL
              AND blocked_at < NOW() - CAST(:timeout AS INTERVAL)
              AND status IN :finalization_statuses
            RETURNING hash, status;
            """
        ).bindparams(bindparam("finalization_statuses", expanding=True))
        # Restore gate (re-checked per step: each commit ends the lock).
        if not worker_control.claim_gate_open(session):
            return 0

        released = session.execute(
            release_finalization_query,
            {
                "timeout": f"{self.transaction_timeout_minutes} minutes",
                "finalization_statuses": list(self._FINALIZATION_ELIGIBLE_STATUSES),
            },
        ).fetchall()
        if released:
            session.commit()
            for row in released:
                logger.info(
                    f"[Worker {self.worker_id}] Released orphaned finalization "
                    f"{row.hash} (status={row.status}, state preserved)"
                )

        # Step 2: reset txs under the limit and bump their counter.
        # Restricted to consensus-recoverable statuses to avoid wiping
        # consensus_data / consensus_history for ACCEPTED-class txs
        # (those are handled by Step 1b above).
        recovery_query = text(
            """
            UPDATE transactions
            SET blocked_at = NULL,
                worker_id = NULL,
                consensus_data = NULL,
                consensus_history = NULL,
                status = 'PENDING',
                recovery_count = recovery_count + 1
            WHERE recovery_count < :max_cycles
              AND status IN :consensus_statuses
              AND NOT (data ? 'appealRecoverySnapshot')
              AND (
                  -- Case 1: Transactions with expired blocks
                  (
                   blocked_at IS NOT NULL
                   AND blocked_at < NOW() - CAST(:timeout AS INTERVAL)
                   -- blocked_at is a claim lease, not a heartbeat. Long
                   -- consensus attempts with rotations can exceed it while
                   -- still progressing, so require progress to be stale too.
                   AND COALESCE(
                       (
                           SELECT to_timestamp(MAX(progress.value::double precision))
                           FROM jsonb_each_text(
                               COALESCE(
                                   transactions.consensus_history->'current_monitoring',
                                   '{}'::jsonb
                               )
                           ) AS progress(key, value)
                           WHERE progress.value ~ '^[0-9]+(\\.[0-9]+)?$'
                       ),
                       blocked_at
                   ) < NOW() - CAST(:timeout AS INTERVAL)
                  )
                  OR
                  -- Case 2: Orphaned transactions in processing states with no block
                  (blocked_at IS NULL
                   AND status IN ('PROPOSING', 'COMMITTING', 'REVEALING')
                   AND created_at < NOW() - CAST(:orphan_timeout AS INTERVAL))
              )
            RETURNING hash, status, recovery_count;
            """
        ).bindparams(bindparam("consensus_statuses", expanding=True))

        # Restore gate (re-checked per step: each commit ends the lock).
        if not worker_control.claim_gate_open(session):
            return 0

        result = session.execute(
            recovery_query,
            {
                "max_cycles": self._max_recovery_cycles,
                "timeout": f"{self.transaction_timeout_minutes} minutes",
                "orphan_timeout": "5 minutes",  # Shorter timeout for orphaned transactions
                "consensus_statuses": list(self._CONSENSUS_RECOVERABLE_STATUSES),
            },
        )
        recovered = result.fetchall()
        if recovered:
            session.commit()
            for row in recovered:
                logger.info(
                    f"[Worker {self.worker_id}] Recovered stuck transaction {row.hash} "
                    f"(was {row.status}, now PENDING, cycle {row.recovery_count}/"
                    f"{self._max_recovery_cycles})"
                )

        # Step 3: safety-net detector for finalization-eligible txs that
        # have been waiting far longer than the finality window. If
        # finalization scheduling is healthy these never appear; if they
        # do, something is starving finalization (e.g., the scheduler
        # bug this comment exists because of) and we want loud signal,
        # not 5 days of silent backlog.
        finality_window = self.consensus_algorithm.finality_window_time
        stuck_threshold_seconds = (
            finality_window * self._stuck_finalization_window_multiplier
        )
        stuck_finalization_query = text(
            """
            SELECT hash, status, to_address,
                   EXTRACT(EPOCH FROM NOW())::bigint
                       - timestamp_awaiting_finalization AS waiting_seconds
            FROM transactions
            WHERE status IN :finalization_statuses
              AND blocked_at IS NULL
              AND timestamp_awaiting_finalization IS NOT NULL
              AND (
                  EXTRACT(EPOCH FROM NOW()) - timestamp_awaiting_finalization
              ) > :threshold_seconds
            ORDER BY timestamp_awaiting_finalization ASC
            LIMIT 50
            """
        ).bindparams(bindparam("finalization_statuses", expanding=True))
        stuck = session.execute(
            stuck_finalization_query,
            {
                "finalization_statuses": list(self._FINALIZATION_ELIGIBLE_STATUSES),
                "threshold_seconds": stuck_threshold_seconds,
            },
        ).fetchall()
        if stuck:
            for row in stuck:
                logger.warning(
                    f"[Worker {self.worker_id}] Finalization-eligible tx "
                    f"{row.hash} (status={row.status}, contract={row.to_address}) "
                    f"has been awaiting finalization for {row.waiting_seconds}s "
                    f"(>{int(stuck_threshold_seconds)}s threshold). "
                    f"Likely finalization-starvation — investigate."
                )

        return len(restored_appeals) + len(recovered)

    async def process_transaction(self, transaction_data: dict, session: Session):
        """
        Process a single transaction through consensus.
        Reuses the exec_transaction logic from ConsensusAlgorithm.

        Args:
            transaction_data: Transaction data dictionary
            session: Database session
        """
        tx_hash = transaction_data.get("hash")

        try:
            async with self._transaction_context(
                tx_hash, transaction_data, session, "transaction"
            ):
                # Handle upgrade transactions specially (no consensus needed)
                from backend.domain.types import TransactionType

                if (
                    transaction_data.get("type")
                    == TransactionType.UPGRADE_CONTRACT.value
                ):
                    await self._process_upgrade_transaction(transaction_data, session)
                    return

                # Convert to Transaction domain object
                transaction = Transaction.from_dict(transaction_data)

                # Import factories here to avoid circular imports
                from backend.consensus.base import (
                    contract_snapshot_factory,
                    contract_processor_factory,
                    transactions_processor_factory,
                    accounts_manager_factory,
                    node_factory,
                )

                # Get or create validators snapshot based on sim_config
                virtual_validators = []
                if transaction.sim_config and transaction.sim_config.validators:
                    # Handle virtual validators for simulation
                    for validator in transaction.sim_config.validators:
                        from backend.node.create_nodes.providers import (
                            get_default_provider_for,
                            validate_provider,
                        )
                        from backend.domain.types import LLMProvider, Validator

                        provider = validator.provider
                        model = validator.model
                        config = validator.config
                        plugin = validator.plugin
                        plugin_config = validator.plugin_config

                        if config is None or plugin is None or plugin_config is None:
                            llm_provider = get_default_provider_for(provider, model)
                        else:
                            llm_provider = LLMProvider(
                                provider=provider,
                                model=model,
                                config=config,
                                plugin=plugin,
                                plugin_config=plugin_config,
                            )
                            validate_provider(llm_provider)

                        account = accounts_manager_factory(session).create_new_account()
                        virtual_validators.append(
                            Validator(
                                address=account.address,
                                private_key=account.key.to_0x_hex(),
                                stake=validator.stake,
                                llmprovider=llm_provider,
                            )
                        )

                # Use appropriate validators snapshot
                if virtual_validators:
                    async with self.validators_manager.temporal_snapshot(
                        virtual_validators
                    ) as validators_snapshot:
                        await self.consensus_algorithm.exec_transaction(
                            transaction,
                            transactions_processor_factory(session),
                            None,  # chain_snapshot not used by state handlers
                            accounts_manager_factory(session),
                            lambda contract_address: contract_snapshot_factory(
                                contract_address, session, transaction
                            ),
                            contract_processor_factory(session),
                            node_factory,
                            validators_snapshot,
                        )
                else:
                    async with self.validators_manager.snapshot() as validators_snapshot:
                        await self.consensus_algorithm.exec_transaction(
                            transaction,
                            transactions_processor_factory(session),
                            None,  # chain_snapshot not used by state handlers
                            accounts_manager_factory(session),
                            lambda contract_address: contract_snapshot_factory(
                                contract_address, session, transaction
                            ),
                            contract_processor_factory(session),
                            node_factory,
                            validators_snapshot,
                        )

                TransactionsProcessor(
                    session
                ).clear_transaction_appeal_recovery_snapshot(transaction.hash)
                session.commit()
                logger.info(
                    f"[Worker {self.worker_id}] Successfully processed transaction {transaction.hash}"
                )

                # Clean up retry tracking on success
                if transaction.hash in self._no_validators_retries:
                    del self._no_validators_retries[transaction.hash]
                if transaction.hash in self._generic_error_retries:
                    del self._generic_error_retries[transaction.hash]
                if transaction.hash in self._leader_crash_retries:
                    del self._leader_crash_retries[transaction.hash]

        except NoValidatorsAvailableError:
            # Handle no-validators case with retry logic and backoff
            logger.warning(
                f"[Worker {self.worker_id}] No validators available for transaction {transaction_data['hash']}"
            )
            raw_data = transaction_data.get("data")
            if isinstance(raw_data, dict) and APPEAL_RECOVERY_SNAPSHOT_KEY in raw_data:
                session.rollback()
                self._restore_admitted_appeal_for_retry(tx_hash)
                await self._handle_generic_error_retry(
                    tx_hash,
                    NoValidatorsAvailableError(
                        "No validators available for appeal recomputation"
                    ),
                    cancel_on_exhaustion=False,
                )
            else:
                await self._handle_no_validators_retry(transaction_data, session)

        except ContractNotFoundError as e:
            # Handle contract not found - mark as ACCEPTED with ERROR execution result
            # This allows the transaction to go through finalization properly
            logger.error(
                f"[Worker {self.worker_id}] Contract not found for transaction {tx_hash}: {e}"
            )
            session.rollback()

            # Import required types for creating error receipt
            import base64
            import time
            from backend.node.types import ExecutionMode, ExecutionResultStatus

            # Create a minimal error receipt for the consensus_data
            error_result = f"Contract {e.address} not found".encode("utf-8")
            error_receipt = {
                "vote": None,
                "execution_result": ExecutionResultStatus.ERROR.value,
                "result": base64.b64encode(error_result).decode("ascii"),
                "calldata": base64.b64encode(b"").decode("ascii"),
                "gas_used": 0,
                "mode": ExecutionMode.LEADER.value,
                "contract_state": {},
                "node_config": {"address": "contract_not_found_handler"},
                "eq_outputs": {},
                "pending_transactions": [],
                "genvm_result": None,
                "processing_time": 0,
            }

            # Mark transaction as ACCEPTED with error consensus_data
            with self.get_session() as error_session:
                tx = error_session.query(Transactions).filter_by(hash=tx_hash).one()
                tx.status = TransactionStatus.ACCEPTED
                tx.timestamp_awaiting_finalization = int(time.time())
                tx.consensus_data = {
                    "votes": {},
                    "leader_receipt": [error_receipt],
                    "validators": [],
                }
                error_session.commit()

                # Send WebSocket notification
                await ConsensusAlgorithm.dispatch_transaction_status_update(
                    TransactionsProcessor(error_session),
                    tx_hash,
                    TransactionStatus.ACCEPTED,
                    self.msg_handler,
                )

            logger.info(
                f"[Worker {self.worker_id}] Transaction {tx_hash} marked as ACCEPTED (with ERROR result) due to contract not found"
            )

    async def _handle_no_validators_retry(
        self, transaction_data: dict, session: Session
    ):
        """
        Handle retry logic when no validators are available.
        Implements exponential backoff and cancels after max retries.

        Args:
            transaction_data: Transaction data dictionary
            session: Database session
        """
        tx_hash = transaction_data["hash"]
        retry_info = self._no_validators_retries.get(
            tx_hash, {"count": 0, "last_attempt": 0}
        )
        retry_info["count"] += 1
        retry_info["last_attempt"] = time.time()
        self._no_validators_retries[tx_hash] = retry_info

        if retry_info["count"] >= self._max_no_validators_retries:
            # Cancel the transaction after max retries
            logger.error(
                f"[Worker {self.worker_id}] Transaction {tx_hash} canceled after "
                f"{retry_info['count']} retries - no validators available"
            )
            tx = session.query(Transactions).filter_by(hash=tx_hash).one()
            tx.status = TransactionStatus.CANCELED
            tx.consensus_data = {
                "error": "no_validators_available",
                "retries": retry_info["count"],
            }
            # Refund sender for payable tx that was never activated
            if tx.value and tx.value > 0 and tx.from_address:
                from backend.database_handler.accounts_manager import AccountsManager

                AccountsManager(session).refund_tx_value(tx_hash, tx.from_address)
            if tx.from_address:
                from backend.database_handler.accounts_manager import AccountsManager

                AccountsManager(session).cancel_tx_fee_accounting_once(
                    tx_hash, tx.from_address, "no_validators_available"
                )
            session.commit()

            # Clean up retry tracking
            del self._no_validators_retries[tx_hash]

            # Send WebSocket notification
            from backend.consensus.base import ConsensusAlgorithm

            await ConsensusAlgorithm.dispatch_transaction_status_update(
                TransactionsProcessor(session),
                tx_hash,
                TransactionStatus.CANCELED,
                self.msg_handler,
            )
        else:
            # Log retry attempt with backoff info
            backoff = self._no_validators_base_backoff * (
                2 ** (retry_info["count"] - 1)
            )
            logger.warning(
                f"[Worker {self.worker_id}] No validators for {tx_hash}, "
                f"retry {retry_info['count']}/{self._max_no_validators_retries}, "
                f"next attempt in {backoff}s"
            )

    async def _handle_generic_error_retry(
        self,
        tx_hash: str,
        error: Exception,
        *,
        cancel_on_exhaustion: bool = True,
        cancel_details: Optional[dict] = None,
    ):
        """
        Handle retry logic for generic errors during transaction processing.
        Implements exponential backoff and normally cancels after
        MAX_GENERIC_ERROR_RETRIES. Paid appeals disable cancellation because
        an infrastructure failure must not invalidate an already-agreed
        decision or strand its appeal custody.

        Args:
            tx_hash: Transaction hash
            error: The exception that occurred
        """
        retry_info = self._generic_error_retries.get(
            tx_hash, {"count": 0, "last_attempt": 0, "last_error": ""}
        )
        retry_info["count"] += 1
        retry_info["last_attempt"] = time.time()
        retry_info["last_error"] = str(error)
        self._generic_error_retries[tx_hash] = retry_info

        if (
            retry_info["count"] >= self.MAX_GENERIC_ERROR_RETRIES
            and cancel_on_exhaustion
        ):
            # Cancel the transaction after max retries
            logger.error(
                f"[Worker {self.worker_id}] Transaction {tx_hash} canceled after "
                f"{retry_info['count']} generic error retries - last error: {error}"
            )
            with self.get_session() as cancel_session:
                tx = cancel_session.query(Transactions).filter_by(hash=tx_hash).one()
                tx.status = TransactionStatus.CANCELED
                tx.consensus_data = {
                    "error": "max_generic_retries_exceeded",
                    "last_error": str(error),
                    "retries": retry_info["count"],
                    **(cancel_details or {}),
                }
                # Refund sender for payable tx that was never activated
                if tx.value and tx.value > 0 and tx.from_address:
                    from backend.database_handler.accounts_manager import (
                        AccountsManager,
                    )

                    AccountsManager(cancel_session).refund_tx_value(
                        tx_hash, tx.from_address
                    )
                if tx.from_address:
                    from backend.database_handler.accounts_manager import (
                        AccountsManager,
                    )

                    AccountsManager(cancel_session).cancel_tx_fee_accounting_once(
                        tx_hash, tx.from_address, "max_generic_retries_exceeded"
                    )
                cancel_session.commit()

                # Send WebSocket notification
                await ConsensusAlgorithm.dispatch_transaction_status_update(
                    TransactionsProcessor(cancel_session),
                    tx_hash,
                    TransactionStatus.CANCELED,
                    self.msg_handler,
                )

            # Clean up retry tracking
            del self._generic_error_retries[tx_hash]
        else:
            backoff = self._generic_error_base_backoff * (
                2
                ** min(
                    retry_info["count"] - 1,
                    self.MAX_GENERIC_ERROR_RETRIES - 1,
                )
            )
            logger.warning(
                f"[Worker {self.worker_id}] Generic error for {tx_hash}, "
                f"retry {retry_info['count']}"
                + (
                    f"/{self.MAX_GENERIC_ERROR_RETRIES}"
                    if cancel_on_exhaustion
                    else " (decision preserved)"
                )
                + ", "
                f"next attempt in {backoff}s - error: {error}"
            )

    async def _handle_leader_crash_retry(
        self, tx_hash: str, tx_type: str, error: GenVMInternalError
    ) -> bool:
        """
        Cap retries on non-classifiable GenVM leader crashes (WASM traps that
        produce no structured error code). Past the cap, finalize the transaction
        with a synthetic error receipt so it reaches a terminal FINALIZED state
        with execution_result=ERROR — same observable outcome as a contract that
        raised an exception.

        Returns:
            True if the cap was hit and the transaction was finalized with an
            error receipt. Caller must NOT reset/release the transaction.
            False if the caller should fall back to the existing reset-retry path.
        """
        retry_info = self._leader_crash_retries.get(
            tx_hash, {"count": 0, "last_attempt": 0}
        )
        retry_info["count"] += 1
        retry_info["last_attempt"] = time.time()
        self._leader_crash_retries[tx_hash] = retry_info

        if retry_info["count"] < self._max_leader_crash_retries:
            logger.warning(
                f"[Worker {self.worker_id}] GenVM hard crash on {tx_type} {tx_hash}, "
                f"retry {retry_info['count']}/{self._max_leader_crash_retries}"
            )
            return False

        # Cap reached — synthesize a leader error receipt and push the tx to
        # ACCEPTED. From there the normal finalization path handles it.
        import base64
        from backend.node.types import ExecutionMode, ExecutionResultStatus

        detail_str = str(error.detail) if error.detail is not None else ""
        if len(detail_str) > 2000:
            detail_str = detail_str[:2000] + "...(truncated)"
        error_description = (
            f"GenVM crashed {retry_info['count']} times with a non-classifiable "
            f"internal error (no structured cause). Detail: {detail_str}"
        )
        error_payload = error_description.encode("utf-8")
        error_receipt = {
            "vote": None,
            "execution_result": ExecutionResultStatus.ERROR.value,
            "result": base64.b64encode(error_payload).decode("ascii"),
            "calldata": base64.b64encode(b"").decode("ascii"),
            "gas_used": 0,
            "mode": ExecutionMode.LEADER.value,
            "contract_state": {},
            "node_config": {"address": "genvm_crash_handler"},
            "eq_outputs": {},
            "pending_transactions": [],
            "genvm_result": {
                "error_code": "INTERNAL_ERROR",
                "error_description": error_description,
                "raw_error": {
                    "causes": error.causes,
                    "ctx": error.ctx,
                    "detail": detail_str,
                },
            },
            "processing_time": 0,
        }

        logger.error(
            f"[Worker {self.worker_id}] Transaction {tx_hash} finalizing with "
            f"synthetic ERROR receipt after {retry_info['count']} leader crashes"
        )

        with self.get_session() as error_session:
            tx = error_session.query(Transactions).filter_by(hash=tx_hash).one()
            tx.status = TransactionStatus.ACCEPTED
            tx.timestamp_awaiting_finalization = int(time.time())
            # Give up the claim in the same commit. The caller skips its
            # release because the transaction is settled, so a claim left here
            # would keep finalization away from this transaction, and from the
            # ones queued behind it on the contract, until stale-claim recovery
            # clears it 30 minutes later.
            tx.blocked_at = None
            tx.worker_id = None
            tx.consensus_data = {
                "votes": {},
                "leader_receipt": [error_receipt],
                "validators": [],
            }
            error_session.commit()

            await ConsensusAlgorithm.dispatch_transaction_status_update(
                TransactionsProcessor(error_session),
                tx_hash,
                TransactionStatus.ACCEPTED,
                self.msg_handler,
            )

        # Clean up retry tracking
        del self._leader_crash_retries[tx_hash]
        return True

    async def _process_upgrade_transaction(
        self, transaction_data: dict, session: Session
    ):
        """
        Process a contract upgrade transaction (type=3). No consensus needed.

        The upgrade closes the contract's earlier lifecycle: decided
        transactions are finalized through the normal finalization path
        (pending paid appeals are refunded first), never-started ones stay
        queued and run on the new code, and the code is applied last.

        Args:
            transaction_data: Transaction data dictionary containing new_code
            session: Database session
        """
        tx_hash = transaction_data["hash"]
        contract_address = transaction_data["to_address"]
        logger.info(
            f"[Worker {self.worker_id}] Processing upgrade transaction {tx_hash} for contract {contract_address}"
        )

        try:
            new_code = self._validate_upgrade(session, transaction_data)
            decided = self._plan_upgrade_close(session, tx_hash, contract_address)
            data = transaction_data.get("data") or {}
            progress = {
                "closed_transactions": [],
                "refunded_appeals": [],
                **(data.get(UPGRADE_CLOSE_KEY) or {}),
            }
            for predecessor in decided:
                await self._force_finalize_for_upgrade(tx_hash, predecessor, progress)
            await self._apply_upgrade_code(session, tx_hash, contract_address, new_code)
        except _UpgradeDeferred as e:
            session.rollback()
            logger.info(
                f"[Worker {self.worker_id}] Deferring upgrade {tx_hash}: "
                f"transaction {e} on {contract_address} may still be running"
            )
            # Keep the lease briefly so the upgrade is not re-claimed in a hot loop.
            await asyncio.sleep(float(os.environ.get("UPGRADE_DEFER_SECONDS", "5")))
        except _UpgradeRejected as e:
            logger.error(
                f"[Worker {self.worker_id}] Contract upgrade rejected for {tx_hash}: {e}"
            )
            session.rollback()
            await self._cancel_upgrade(session, tx_hash, e.consensus_data)
        except Exception as e:
            logger.error(
                f"[Worker {self.worker_id}] Contract upgrade failed for {tx_hash}: {e}",
                exc_info=True,
            )
            session.rollback()
            # Finalized predecessors stay final; the code is applied on retry.
            await self._handle_generic_error_retry(
                tx_hash, e, cancel_details={"upgrade_result": "failed"}
            )

    def _validate_upgrade(self, session: Session, transaction_data: dict) -> str:
        from backend.database_handler.models import CurrentState

        contract_address = transaction_data["to_address"]
        new_code = (transaction_data.get("data") or {}).get("new_code")
        if not new_code:
            raise _UpgradeRejected(
                _upgrade_failed("Missing new_code in transaction data")
            )
        contract = (
            session.query(CurrentState).filter_by(id=contract_address).one_or_none()
        )
        if not contract:
            raise _UpgradeRejected(
                _upgrade_failed(f"Contract {contract_address} not found")
            )
        if (
            not contract.data
            or "state" not in contract.data
            or "accepted" not in contract.data["state"]
            or "finalized" not in contract.data["state"]
        ):
            raise _UpgradeRejected(
                _upgrade_failed(
                    f"Contract {contract_address} has invalid state structure"
                )
            )
        try:
            compile(new_code, "<upgrade>", "exec")
        except SyntaxError as e:
            raise _UpgradeRejected(
                _upgrade_failed(f"Invalid Python syntax: {e}")
            ) from e
        session.rollback()
        return new_code

    def _plan_upgrade_close(
        self, session: Session, upgrade_hash: str, contract_address: str
    ) -> list[str]:
        """Return the decided transactions to finalize before the upgrade applies."""
        rows = session.execute(
            text(
                """
                SELECT hash, status, blocked_at
                FROM transactions
                WHERE to_address = :contract
                    AND hash != :hash
                    AND status NOT IN ('FINALIZED', 'CANCELED')
                ORDER BY queue_order ASC
                FOR UPDATE
                """
            ),
            {"contract": contract_address, "hash": upgrade_hash},
        ).all()
        for row in rows:
            # A stale lease or mid-consensus row may belong to a slow live worker.
            if row.blocked_at is not None or str(row.status) in (
                "PROPOSING",
                "COMMITTING",
                "REVEALING",
            ):
                raise _UpgradeDeferred(row.hash)
        decided = [
            row.hash
            for row in rows
            if str(row.status) in self._FINALIZATION_ELIGIBLE_STATUSES
        ]

        # Never touch a predecessor unless every one of them can finalize.
        transactions_processor = TransactionsProcessor(session)
        for predecessor in decided:
            transaction = Transaction.from_dict(
                transactions_processor.get_transaction_by_hash(predecessor)
            )
            receipts = (
                transaction.consensus_data.leader_receipt
                if transaction.consensus_data is not None
                else None
            )
            receipt = receipts[0] if receipts else None
            if (
                transaction.status != TransactionStatus.ACCEPTED
                or receipt is None
                or receipt.execution_result != ExecutionResultStatus.SUCCESS
            ):
                continue
            try:
                resolve_finalization_state(
                    self._finalization_context(transaction, session), receipt
                )
            except FinalizationStateError as e:
                raise _UpgradeRejected(
                    _upgrade_failed(
                        "predecessor_finalization_state", transaction=predecessor
                    )
                ) from e
        session.rollback()
        return decided

    def _finalization_context(
        self, transaction: Transaction, session: Session
    ) -> TransactionContext:
        from backend.consensus.base import (
            contract_snapshot_factory,
            contract_processor_factory,
            node_factory,
        )

        return TransactionContext(
            transaction=transaction,
            transactions_processor=TransactionsProcessor(session),
            chain_snapshot=None,
            accounts_manager=AccountsManager(session),
            contract_snapshot_factory=lambda contract_address: contract_snapshot_factory(
                contract_address, session, transaction
            ),
            contract_processor=contract_processor_factory(session),
            node_factory=node_factory,
            msg_handler=self.msg_handler,
            consensus_service=self.consensus_service,
            validators_snapshot=None,
            genvm_manager=self.consensus_algorithm.genvm_manager,
        )

    def _record_upgrade_progress(
        self, session: Session, upgrade_hash: str, progress: dict
    ) -> None:
        """Persist close progress and renew the lease; fail if the lease was lost."""
        owned = session.execute(
            text(
                """
                UPDATE transactions
                SET blocked_at = NOW(),
                    data = jsonb_set(
                        COALESCE(data, '{}'::jsonb),
                        CAST(:path AS text[]),
                        CAST(:progress AS jsonb),
                        true
                    )
                WHERE hash = :hash
                    AND worker_id = :worker_id
                    AND status = 'PENDING'
                RETURNING hash
                """
            ),
            {
                "hash": upgrade_hash,
                "worker_id": self.worker_id,
                "path": [UPGRADE_CLOSE_KEY],
                "progress": json.dumps(progress),
            },
        ).first()
        if owned is None:
            raise RuntimeError(
                f"Upgrade {upgrade_hash} is no longer leased by worker {self.worker_id}"
            )

    async def _force_finalize_for_upgrade(
        self, upgrade_hash: str, predecessor: str, progress: dict
    ) -> None:
        with self.get_session() as fin_session:
            row = fin_session.execute(
                text(
                    "SELECT status, appealed, data ? :snapshot_key AS has_snapshot"
                    " FROM transactions WHERE hash = :hash FOR UPDATE"
                ),
                {"hash": predecessor, "snapshot_key": APPEAL_RECOVERY_SNAPSHOT_KEY},
            ).first()
            if row is None or str(row.status) not in (
                self._FINALIZATION_ELIGIBLE_STATUSES
            ):
                # Finalized by an earlier attempt.
                fin_session.rollback()
                return

            refund = None
            if row.appealed or row.has_snapshot:
                refund = AccountsManager(fin_session).abort_pending_appeal_admission(
                    predecessor, "upgrade_closed_lifecycle"
                )
            if refund is not None:
                progress["refunded_appeals"].append(
                    {"transaction": predecessor, "refund": refund}
                )
            if predecessor not in progress["closed_transactions"]:
                progress["closed_transactions"].append(predecessor)
            # Same commit as the refund, so a retry never records or refunds twice.
            self._record_upgrade_progress(fin_session, upgrade_hash, progress)
            fin_session.commit()
            if refund is not None:
                self._publish_appeal_update(
                    predecessor, "Appeal refunded because the contract was upgraded"
                )

            transaction_data = TransactionsProcessor(
                fin_session
            ).get_transaction_by_hash(predecessor)
            transaction = Transaction.from_dict(transaction_data)
            logger.info(
                f"[Worker {self.worker_id}] Finalizing {predecessor} before upgrade {upgrade_hash}"
            )
            transaction = await self._repair_accepted_delivery(
                transaction, transaction_data, fin_session
            )
            await self._finalize_transaction(transaction, fin_session)
            fin_session.commit()

        await self.usage_metrics_service.send_finalized_transaction_metrics(
            transaction, transaction_data
        )

    async def _apply_upgrade_code(
        self,
        session: Session,
        tx_hash: str,
        contract_address: str,
        new_code: str,
    ) -> None:
        from backend.database_handler.models import CurrentState

        contract = (
            session.query(CurrentState)
            .filter_by(id=contract_address)
            .with_for_update()
            .populate_existing()
            .one_or_none()
        )
        upgrade = (
            session.query(Transactions)
            .filter_by(hash=tx_hash)
            .with_for_update()
            .populate_existing()
            .one()
        )
        if (
            upgrade.status != TransactionStatus.PENDING
            or upgrade.worker_id != self.worker_id
        ):
            session.rollback()
            logger.warning(
                f"[Worker {self.worker_id}] Upgrade {tx_hash} is no longer owned and pending; not applying"
            )
            return
        if contract is None or "state" not in (contract.data or {}):
            raise _UpgradeRejected(
                _upgrade_failed(f"Contract {contract_address} not found")
            )

        still_open = session.execute(
            text(
                """
                SELECT hash FROM transactions
                WHERE to_address = :contract
                    AND hash != :hash
                    AND status NOT IN ('FINALIZED', 'CANCELED')
                    AND (
                        blocked_at IS NOT NULL
                        OR status IN :open_statuses
                    )
                LIMIT 1
                """
            ).bindparams(bindparam("open_statuses", expanding=True)),
            {
                "contract": contract_address,
                "hash": tx_hash,
                "open_statuses": [
                    *self._FINALIZATION_ELIGIBLE_STATUSES,
                    "PROPOSING",
                    "COMMITTING",
                    "REVEALING",
                ],
            },
        ).first()
        if still_open is not None:
            raise RuntimeError(
                f"Transaction {still_open.hash} reopened before upgrade {tx_hash} applied"
            )

        # A recompute must not restore its pre-upgrade appeal decision after a crash.
        session.execute(
            text(
                """
                UPDATE transactions
                SET data = data - :snapshot_key
                WHERE to_address = :contract
                    AND hash != :hash
                    AND status IN ('PENDING', 'ACTIVATED')
                    AND data ? :snapshot_key
                """
            ),
            {
                "contract": contract_address,
                "hash": tx_hash,
                "snapshot_key": APPEAL_RECOVERY_SNAPSHOT_KEY,
            },
        )

        code_slot_key, code_slot_value = upgrade_code_slot(
            new_code, contract.genvm_executor_selector
        )
        contract.data = {
            "state": {
                "accepted": {
                    **contract.data["state"]["accepted"],
                    code_slot_key: code_slot_value,
                },
                "finalized": {
                    **contract.data["state"]["finalized"],
                    code_slot_key: code_slot_value,
                },
            },
        }
        progress = (upgrade.data or {}).get(UPGRADE_CLOSE_KEY) or {}
        upgrade.consensus_data = {
            "upgrade_result": "success",
            "contract_address": contract_address,
            "closed_transactions": progress.get("closed_transactions", []),
            "refunded_appeals": progress.get("refunded_appeals", []),
            "applied_at": int(time.time()),
        }
        # The status update commits the code, receipt and FINALIZED together.
        await ConsensusAlgorithm.dispatch_transaction_status_update(
            TransactionsProcessor(session),
            tx_hash,
            TransactionStatus.FINALIZED,
            self.msg_handler,
        )
        self._generic_error_retries.pop(tx_hash, None)
        logger.info(
            f"[Worker {self.worker_id}] Contract {contract_address} upgraded successfully via tx {tx_hash}"
        )

    async def _cancel_upgrade(
        self, session: Session, tx_hash: str, consensus_data: dict
    ) -> None:
        try:
            tx = session.query(Transactions).filter_by(hash=tx_hash).one()
            if tx.status != TransactionStatus.PENDING:
                session.rollback()
                return
            tx.consensus_data = consensus_data
            await ConsensusAlgorithm.dispatch_transaction_status_update(
                TransactionsProcessor(session),
                tx_hash,
                TransactionStatus.CANCELED,
                self.msg_handler,
            )
            self._generic_error_retries.pop(tx_hash, None)
        except Exception as update_error:
            session.rollback()
            logger.error(
                f"[Worker {self.worker_id}] Failed to update failed upgrade tx status: {update_error}"
            )

    async def _repair_accepted_delivery(
        self, transaction: Transaction, transaction_data: dict, session: Session
    ) -> Transaction:
        """Replay a missed acceptance-phase delivery; returns the reloaded tx."""
        if not _acceptance_dispatch_pending(transaction_data):
            return transaction
        from backend.consensus.base import (
            accounts_manager_factory,
            contract_snapshot_factory,
            contract_processor_factory,
            node_factory,
            transactions_processor_factory,
        )

        logger.info(
            f"[Worker {self.worker_id}] Repairing accepted message delivery "
            f"for transaction {transaction.hash}"
        )
        transactions_processor = transactions_processor_factory(session)
        await self.consensus_algorithm.repair_accepted_message_delivery(
            transaction,
            transactions_processor,
            accounts_manager_factory(session),
            lambda contract_address: contract_snapshot_factory(
                contract_address, session, transaction
            ),
            contract_processor_factory(session),
            node_factory,
        )
        latest_transaction = transactions_processor.get_transaction_by_hash(
            transaction.hash
        )
        if latest_transaction is None:
            return transaction
        return Transaction.from_dict(latest_transaction)

    async def _finalize_transaction(
        self, transaction: Transaction, session: Session
    ) -> None:
        from backend.consensus.base import (
            accounts_manager_factory,
            contract_snapshot_factory,
            contract_processor_factory,
            node_factory,
            transactions_processor_factory,
        )

        await self.consensus_algorithm.process_finalization(
            transaction,
            transactions_processor_factory(session),
            None,  # chain_snapshot not needed for finalization
            accounts_manager_factory(session),
            lambda contract_address: contract_snapshot_factory(
                contract_address, session, transaction
            ),
            contract_processor_factory(session),
            node_factory,
        )

    async def process_finalization(self, finalization_data: dict, session: Session):
        """
        Process a transaction that's ready for finalization.

        Args:
            finalization_data: Transaction data dictionary
            session: Database session
        """
        tx_hash = finalization_data.get("hash")

        try:
            async with self._transaction_context(
                tx_hash, finalization_data, session, "finalization"
            ):
                # Convert to Transaction domain object
                transaction = Transaction.from_dict(finalization_data)

                from backend.consensus.base import transactions_processor_factory

                transaction = await self._repair_accepted_delivery(
                    transaction, finalization_data, session
                )

                # Check if can finalize (appeal window expired)
                can_finalize = self.consensus_algorithm.can_finalize_transaction(
                    transactions_processor_factory(session),
                    transaction,
                    0,  # index in queue (not used in our case)
                    [finalization_data],  # mock queue with just this transaction
                )

                if can_finalize:
                    logger.info(
                        f"[Worker {self.worker_id}] Finalizing transaction {transaction.hash}"
                    )

                    await self._finalize_transaction(transaction, session)

                    session.commit()
                    logger.info(
                        f"[Worker {self.worker_id}] Successfully finalized transaction {transaction.hash}"
                    )
                    self._no_validators_retries.pop(transaction.hash, None)
                    self._generic_error_retries.pop(transaction.hash, None)

                    # Send usage metrics to external API (non-blocking)
                    await self.usage_metrics_service.send_finalized_transaction_metrics(
                        transaction, finalization_data
                    )
                else:
                    logger.debug(
                        f"[Worker {self.worker_id}] Transaction {transaction.hash} not ready for finalization yet (appeal window active)"
                    )

        except ContractNotFoundError as e:
            # Handle contract not found during finalization - mark as FINALIZED
            # This prevents infinite retry loop for transactions targeting non-existent contracts
            logger.error(
                f"[Worker {self.worker_id}] Contract not found during finalization {tx_hash}: {e}"
            )
            session.rollback()

            # Mark transaction as FINALIZED since it can't be processed further
            with self.get_session() as error_session:
                transactions_processor = TransactionsProcessor(error_session)

                # Send WebSocket notification to mark as FINALIZED
                await ConsensusAlgorithm.dispatch_transaction_status_update(
                    transactions_processor,
                    tx_hash,
                    TransactionStatus.FINALIZED,
                    self.msg_handler,
                )
                tx = error_session.query(Transactions).filter_by(hash=tx_hash).one()
                refund_recipient = tx.origin_address or tx.from_address
                if refund_recipient:
                    AccountsManager(error_session).settle_tx_fee_accounting_once(
                        tx_hash,
                        refund_recipient,
                        reason="finalized_contract_not_found",
                    )
                error_session.commit()

            logger.info(
                f"[Worker {self.worker_id}] Transaction {tx_hash} marked as FINALIZED due to contract not found during finalization"
            )

    async def process_appeal(self, appeal_data: dict, session: Session):
        """
        Process an appealed transaction through the appeal logic.

        Args:
            appeal_data: Appeal transaction data dictionary
            session: Database session
        """
        tx_hash = appeal_data.get("hash")

        try:
            async with self._transaction_context(
                tx_hash, appeal_data, session, "appeal"
            ):
                # Convert to Transaction domain object
                transaction = Transaction.from_dict(appeal_data)

                logger.info(
                    f"[Worker {self.worker_id}] Processing appeal for transaction {transaction.hash} with status {appeal_data['status']}"
                )

                # Import factories
                from backend.consensus.base import (
                    contract_snapshot_factory,
                    contract_processor_factory,
                    transactions_processor_factory,
                    accounts_manager_factory,
                    node_factory,
                )

                # Process the appeal based on status
                transactions_processor = transactions_processor_factory(session)
                accounts_manager = accounts_manager_factory(session)

                async with self.validators_manager.snapshot() as validators_snapshot:
                    if transaction.status == TransactionStatus.UNDETERMINED:
                        # Leader appeal
                        await self.consensus_algorithm.process_leader_appeal(
                            transaction,
                            transactions_processor,
                            None,  # chain_snapshot not used by state handlers
                            accounts_manager,
                            lambda contract_address: contract_snapshot_factory(
                                contract_address, session, transaction
                            ),
                            contract_processor_factory(session),
                            node_factory,
                            validators_snapshot,
                        )
                    elif transaction.status == TransactionStatus.LEADER_TIMEOUT:
                        # Leader timeout appeal
                        await self.consensus_algorithm.process_leader_timeout_appeal(
                            transaction,
                            transactions_processor,
                            None,  # chain_snapshot not used by state handlers
                            accounts_manager,
                            lambda contract_address: contract_snapshot_factory(
                                contract_address, session, transaction
                            ),
                            contract_processor_factory(session),
                            node_factory,
                            validators_snapshot,
                        )
                    else:
                        # Validator appeal (ACCEPTED or VALIDATORS_TIMEOUT)
                        await self.consensus_algorithm.process_validator_appeal(
                            transaction,
                            transactions_processor,
                            None,  # chain_snapshot not used by state handlers
                            accounts_manager,
                            lambda contract_address: contract_snapshot_factory(
                                contract_address, session, transaction
                            ),
                            contract_processor_factory(session),
                            node_factory,
                            validators_snapshot,
                        )

                transactions_processor.clear_transaction_appeal_recovery_snapshot(
                    transaction.hash, include_pending=False
                )
                session.commit()
                self._publish_appeal_update(transaction.hash, "Appeal finished")
                self._generic_error_retries.pop(transaction.hash, None)
                self._leader_crash_retries.pop(transaction.hash, None)
                logger.info(
                    f"[Worker {self.worker_id}] Successfully processed appeal for transaction {transaction.hash}"
                )

        except ContractNotFoundError as e:
            logger.error(
                f"[Worker {self.worker_id}] Contract not found during appeal {tx_hash}: {e}"
            )
            session.rollback()

            with self.get_session() as error_session:
                transactions_processor = TransactionsProcessor(error_session)
                accounts_manager = AccountsManager(error_session)

                # The appeal never produced an outcome. Finalizing the original
                # decision must not make its admitted bond look like a failed
                # appeal: unwind the exact admission first, refunding both bond
                # principal and induced-work funding to the appealer.
                accounts_manager.abort_tx_appeal_admission_once(
                    tx_hash,
                    "contract_not_found_during_appeal",
                )

                await ConsensusAlgorithm.dispatch_transaction_status_update(
                    transactions_processor,
                    tx_hash,
                    TransactionStatus.FINALIZED,
                    self.msg_handler,
                )
                tx = error_session.query(Transactions).filter_by(hash=tx_hash).one()
                refund_recipient = tx.origin_address or tx.from_address
                if refund_recipient:
                    accounts_manager.settle_tx_fee_accounting_once(
                        tx_hash,
                        refund_recipient,
                        reason="finalized_contract_not_found_during_appeal",
                    )
                error_session.commit()

            logger.info(
                f"[Worker {self.worker_id}] Transaction {tx_hash} marked as FINALIZED due to contract not found during appeal"
            )

    def _publish_appeal_update(self, tx_hash: str, message: str) -> None:
        # Studio fetches the receipt when this event arrives. The outcome is
        # already committed, so a notification error must not retry the appeal.
        try:
            self.msg_handler.send_message(
                transaction_appeal_updated_event(tx_hash, message),
                log_to_terminal=False,
            )
        except Exception:
            logger.exception("Failed to publish appeal update for {}", tx_hash)

    def _log_query_result(
        self,
        query_name: str,
        result: Optional[Any],
        duration_seconds: float,
    ) -> None:
        """
        Emit a low-frequency log with query duration and outcome.
        Uses DEBUG level to reduce log noise - these are internal polling operations.
        """
        state = self._query_log_state.get(query_name)
        if state is None:
            return

        state["polls"] += 1
        now_monotonic = time.monotonic()
        if now_monotonic - state["last_log"] < self._query_log_interval:
            return

        result_text = "returned a row" if result is not None else "returned no rows"
        logger.debug(
            f"[Worker {self.worker_id}] {state['label']} query {result_text}: {result!r} "
            f"in {duration_seconds:.3f}s (polls since last log: {state['polls']})"
        )
        state["last_log"] = now_monotonic
        state["polls"] = 0

    def _backoff_window(self, tx_hash: str) -> Optional[tuple[str, float, float]]:
        """
        Return (kind, elapsed, backoff) if the transaction is inside a retry
        backoff window, None otherwise.
        """
        now = time.time()

        retry_info = self._no_validators_retries.get(tx_hash)
        if retry_info:
            backoff = self._no_validators_base_backoff * (
                2 ** (retry_info["count"] - 1)
            )
            elapsed = now - retry_info["last_attempt"]
            if elapsed < backoff:
                return "no-validators", elapsed, backoff

        generic_info = self._generic_error_retries.get(tx_hash)
        if generic_info:
            backoff = self._generic_error_base_backoff * (
                2
                ** min(
                    generic_info["count"] - 1,
                    self.MAX_GENERIC_ERROR_RETRIES - 1,
                )
            )
            elapsed = now - generic_info["last_attempt"]
            if elapsed < backoff:
                return "generic-error", elapsed, backoff

        return None

    def _backoff_hashes(self) -> list[str]:
        """Hashes of transactions currently inside a retry backoff window."""
        candidates = set(self._no_validators_retries) | set(self._generic_error_retries)
        return sorted(h for h in candidates if self._backoff_window(h) is not None)

    def _is_in_backoff(self, transaction_data: dict) -> bool:
        """
        Check if a transaction is in backoff due to no validators or generic errors.

        Args:
            transaction_data: Transaction data dictionary

        Returns:
            True if transaction is in backoff period, False otherwise
        """
        tx_hash = transaction_data["hash"]
        window = self._backoff_window(tx_hash)
        if window is None:
            return False

        kind, elapsed, backoff = window
        logger.debug(
            f"[Worker {self.worker_id}] Transaction {tx_hash} in {kind} backoff "
            f"({elapsed:.1f}s < {backoff}s)"
        )
        return True

    async def _process_transaction_task(self, transaction_data: dict):
        """Task wrapper for processing a transaction with its own session."""
        with self.get_session() as session:
            await self.process_transaction(transaction_data, session)

    async def _process_finalization_task(self, finalization_data: dict):
        """Task wrapper for processing a finalization with its own session."""
        with self.get_session() as session:
            await self.process_finalization(finalization_data, session)

    async def _process_appeal_task(self, appeal_data: dict):
        """Task wrapper for processing an appeal with its own session."""
        with self.get_session() as session:
            await self.process_appeal(appeal_data, session)

    def _spawn(self, coro, epoch: int) -> asyncio.Task:
        """Start a processing task tagged with the restore epoch of its claim.

        Every DB transaction the task (and anything it spawns or runs in a
        thread) opens is fenced against that epoch: after a snapshot restore
        it can no longer write (worker_control.install_write_fence).
        """
        context = contextvars.copy_context()
        context.run(worker_control.TASK_RESTORE_EPOCH.set, epoch)
        task = asyncio.create_task(coro, context=context)
        self._active_tasks.add(task)
        return task

    async def _try_claim_work(self, session: Session) -> bool:
        """
        Try to claim and spawn task for next work item.

        Args:
            session: Database session for claiming work

        Returns:
            True if work was claimed and task spawned, False otherwise
        """
        # Our own release cleanup still running: claiming now would hand the
        # sweep in release_in_flight() a claim that isn't stale.
        if self.is_releasing:
            return False

        # Restore gate: while a snapshot restore holds it, no claims at all.
        # The shared lock lives until this session's transaction ends, i.e.
        # it covers the claim UPDATE that follows. It is re-checked before
        # every claim because a backoff release below commits (ending the
        # transaction and with it the lock). The restore epoch is read in the
        # same transaction: it can't change while the gate is held shared, so
        # it is the epoch the claim belongs to (see _spawn).
        if not worker_control.claim_gate_open(session):
            return False
        epoch = worker_control.current_restore_epoch(session)

        # Priority: appeals > finalizations > transactions

        appeal_data = await self.claim_next_appeal(session)
        if appeal_data:
            tx_hash = appeal_data["hash"]
            if not self._is_in_backoff(appeal_data):
                logger.debug(
                    f"[Worker {self.worker_id}] Claimed appeal for transaction {tx_hash}"
                )
                self._spawn(self._process_appeal_task(appeal_data), epoch)
                return True
            self.release_transaction(session, tx_hash)
            if not worker_control.claim_gate_open(session):
                return False
            epoch = worker_control.current_restore_epoch(session)

        finalization_data = await self.claim_next_finalization(
            session, exclude_hashes=self._backoff_hashes()
        )
        if finalization_data:
            tx_hash = finalization_data["hash"]
            # Backoff can start after the exclusion list was built.
            if not self._is_in_backoff(finalization_data):
                logger.debug(
                    f"[Worker {self.worker_id}] Claimed finalization for transaction {tx_hash}"
                )
                self._spawn(self._process_finalization_task(finalization_data), epoch)
                return True
            self.release_transaction(session, tx_hash)
            if not worker_control.claim_gate_open(session):
                return False
            epoch = worker_control.current_restore_epoch(session)

        transaction_data = await self.claim_next_transaction(session)
        if transaction_data:
            tx_hash = transaction_data["hash"]
            # Check backoff for no-validators retry
            if not self._is_in_backoff(transaction_data):
                logger.debug(f"[Worker {self.worker_id}] Claimed transaction {tx_hash}")
                self._spawn(self._process_transaction_task(transaction_data), epoch)
                return True
            else:
                # Release transaction if in backoff
                self.release_transaction(session, tx_hash)

        return False

    async def run(self):
        """
        Main worker loop that continuously claims and processes transactions, appeals, and finalizations.
        Supports parallel processing when MAX_PARALLEL_TXS_PER_WORKER > 1.
        """
        logger.info(
            f"[Worker {self.worker_id}] Starting consensus worker "
            f"(max_parallel_txs={self.max_parallel_txs})"
        )

        recovery_counter = 0

        while self.running:
            try:
                # Cleanup completed tasks and handle any exceptions
                done_tasks = {t for t in self._active_tasks if t.done()}
                for task in done_tasks:
                    self._active_tasks.discard(task)
                    # Tasks cancelled by release_in_flight() are expected;
                    # task.result() would raise CancelledError (not an
                    # Exception) and kill the loop.
                    if task.cancelled():
                        continue
                    if isinstance(task.exception(), worker_control.WorkerFencedError):
                        logger.warning(
                            f"[Worker {self.worker_id}] Stopped a task claimed before "
                            f"a snapshot restore: {task.exception()}"
                        )
                        continue
                    # Handle any exceptions from completed tasks
                    try:
                        task.result()
                    except Exception as e:
                        logger.exception(f"[Worker {self.worker_id}] Task failed: {e}")

                # Check if shutdown has been requested (graceful shutdown during K8s scale-down)
                if self.should_shutdown and self.should_shutdown():
                    logger.info(
                        f"[Worker {self.worker_id}] Shutdown requested, waiting for "
                        f"{len(self._active_tasks)} active tasks to complete"
                    )
                    # Wait for active tasks to complete
                    if self._active_tasks:
                        await asyncio.gather(
                            *self._active_tasks, return_exceptions=True
                        )
                    self.running = False
                    break

                with self.get_session() as session:
                    # Periodically recover stuck transactions (every 12 iterations = ~60 seconds)
                    recovery_counter += 1
                    if recovery_counter >= 12 and not self.is_releasing:
                        recovery_counter = 0
                        recovered = await self.recover_stuck_transactions(session)
                        if recovered > 0:
                            logger.info(
                                f"[Worker {self.worker_id}] Recovered {recovered} stuck transactions"
                            )

                    # Claim and process while we have capacity
                    if len(self._active_tasks) < self.max_parallel_txs:
                        claimed = await self._try_claim_work(session)
                        if claimed:
                            # Try to claim more immediately if we have capacity
                            continue

                # Wait for a task to complete or poll interval
                if self._active_tasks:
                    done, _ = await asyncio.wait(
                        self._active_tasks,
                        timeout=self.poll_interval,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                else:
                    # No active tasks, wait before polling again
                    await asyncio.sleep(self.poll_interval)

            except Exception as e:
                logger.exception(f"[Worker {self.worker_id}] Error in main loop: {e}")
                await asyncio.sleep(self.poll_interval)

    def stop(self):
        """Stop the worker gracefully. Active tasks will complete naturally in run() shutdown logic."""
        logger.info(
            f"[Worker {self.worker_id}] Stopping consensus worker "
            f"({len(self._active_tasks)} active tasks)"
        )
        self.running = False
