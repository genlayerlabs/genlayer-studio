from sqlalchemy import event, text
from sqlalchemy.orm import sessionmaker
import pytest
from unittest.mock import patch, MagicMock
import os
import math
import threading
from datetime import datetime
from types import SimpleNamespace
from web3 import Web3
from web3.providers import BaseProvider

from backend.database_handler.transactions_processor import (
    TransactionStatus,
    TransactionsProcessor,
    TransactionAddressFilter,
)
from backend.database_handler.models import EvmEnvelope, Transactions
from backend.consensus.types import ConsensusRound
from backend.consensus.base import _external_message_pending_freeze_total
from backend.domain.types import TransactionType
from backend.node.types import ExecutionResultStatus


_tx_counter = 0


def _make_tx(tp, **overrides):
    """Create a transaction with sensible defaults and unique hash."""
    global _tx_counter
    _tx_counter += 1
    defaults = dict(
        from_address="0x9F0e84243496AcFB3Cd99D02eA59673c05901501",
        to_address="0xAcec3A6d871C25F591aBd4fC24054e524BBbF794",
        data={"key": "value"},
        value=1.0,
        type=1,
        nonce=0,
        leader_only=True,
        config_rotation_rounds=3,
        triggered_by_hash=None,
        transaction_hash=f"0x{_tx_counter:064x}",
    )
    defaults.update(overrides)
    tx_hash = tp.insert_transaction(**{k: v for k, v in defaults.items()})
    tp.session.commit()
    return tx_hash


def _create_mock_web3_instance(is_connected: bool):
    """Helper function to create a mock Web3 instance with specified connection status."""
    web3_instance = Web3(MagicMock(spec=BaseProvider))
    web3_instance.eth = MagicMock()
    web3_instance.eth.accounts = ["0x0000000000000000000000000000000000000000"]

    call_count = {"count": 0}

    def mock_get_transaction_count(address, block_identifier="latest"):
        result = call_count["count"]
        call_count["count"] += 1
        return result

    web3_instance.eth.get_transaction_count = mock_get_transaction_count
    web3_instance.is_connected = MagicMock(return_value=is_connected)

    return web3_instance


@pytest.fixture
def mock_env_and_web3_connected():
    with patch.dict(
        os.environ,
        {
            "HARDHAT_PORT": "8545",
            "HARDHAT_URL": "http://localhost",
            "HARDHAT_PRIVATE_KEY": "0x0123456789",
        },
    ), patch("web3.Web3.HTTPProvider"):
        web3_instance = _create_mock_web3_instance(is_connected=True)

        with patch(
            "backend.database_handler.transactions_processor.Web3",
            return_value=web3_instance,
        ):
            yield web3_instance


@pytest.fixture
def mock_env_and_web3_disconnected():
    with patch.dict(
        os.environ,
        {
            "HARDHAT_PORT": "8545",
            "HARDHAT_URL": "http://localhost",
            "HARDHAT_PRIVATE_KEY": "0x0123456789",
        },
    ), patch("web3.Web3.HTTPProvider"):
        web3_instance = _create_mock_web3_instance(is_connected=False)

        with patch(
            "backend.database_handler.transactions_processor.Web3",
            return_value=web3_instance,
        ):
            yield web3_instance


def test_transactions_processor(
    transactions_processor: TransactionsProcessor, mock_env_and_web3_connected
):
    # Override the web3 instance in the transactions_processor with our mock
    transactions_processor.web3 = mock_env_and_web3_connected

    from_address = "0x9F0e84243496AcFB3Cd99D02eA59673c05901501"
    to_address = "0xAcec3A6d871C25F591aBd4fC24054e524BBbF794"
    data = {"key": "value"}
    value = 2.0
    transaction_type = 1
    nonce = 0

    # Used to test the triggered_by field
    # Use explicit hash to avoid conflicts
    first_transaction_hash = transactions_processor.insert_transaction(
        from_address,
        to_address,
        data,
        value,
        transaction_type,
        nonce,
        True,
        3,
        None,
        transaction_hash=f"0x{'1' * 64}",  # Explicit unique hash
    )
    transactions_processor.session.commit()

    # Use different value to ensure different hash
    actual_transaction_hash = transactions_processor.insert_transaction(
        from_address,
        to_address,
        data,
        value * 2,  # Different value to get different hash
        transaction_type,
        nonce + 1,
        True,
        3,
        first_transaction_hash,
        transaction_hash=f"0x{'2' * 64}",  # Explicit unique hash
    )

    actual_transaction = transactions_processor.get_transaction_by_hash(
        actual_transaction_hash
    )

    assert actual_transaction["from_address"] == from_address
    assert actual_transaction["to_address"] == to_address
    assert actual_transaction["data"] == data
    assert math.isclose(actual_transaction["value"], value * 2)  # Updated value
    assert actual_transaction["type"] == transaction_type
    assert actual_transaction["status"] == TransactionStatus.PENDING.value
    assert actual_transaction["hash"] == actual_transaction_hash
    created_at = actual_transaction["created_at"]
    assert datetime.fromisoformat(created_at)
    assert actual_transaction["leader_only"] is True
    assert actual_transaction["triggered_by"] == first_transaction_hash
    new_status = TransactionStatus.ACCEPTED
    transactions_processor.update_transaction_status(
        actual_transaction_hash, new_status
    )

    actual_transaction = transactions_processor.get_transaction_by_hash(
        actual_transaction_hash
    )

    assert actual_transaction["status"] == new_status.value
    assert actual_transaction["hash"] == actual_transaction_hash
    assert actual_transaction["from_address"] == from_address
    assert actual_transaction["to_address"] == to_address
    assert actual_transaction["data"] == data
    assert math.isclose(actual_transaction["value"], value * 2)  # Updated value
    assert actual_transaction["type"] == transaction_type
    assert actual_transaction["created_at"] == created_at
    assert actual_transaction["leader_only"] is True

    consensus_data = {"result": "success"}
    transactions_processor.set_transaction_result(
        actual_transaction_hash, consensus_data
    )

    new_status = TransactionStatus.FINALIZED
    transactions_processor.update_transaction_status(
        actual_transaction_hash, new_status
    )

    actual_transaction = transactions_processor.get_transaction_by_hash(
        actual_transaction_hash
    )

    assert actual_transaction["status"] == TransactionStatus.FINALIZED.value
    assert actual_transaction["consensus_data"] == consensus_data
    assert actual_transaction["hash"] == actual_transaction_hash
    assert actual_transaction["from_address"] == from_address
    assert actual_transaction["to_address"] == to_address
    assert actual_transaction["data"] == data
    assert math.isclose(actual_transaction["value"], value * 2)  # Updated value
    assert actual_transaction["type"] == transaction_type
    assert actual_transaction["created_at"] == created_at


def test_get_highest_timestamp(transactions_processor: TransactionsProcessor):
    pass

    # Initially should return 0 when no transactions exist
    assert transactions_processor.get_highest_timestamp() == 0

    # Create some transactions with different timestamps
    from_address = "0x9F0e84243496AcFB3Cd99D02eA59673c05901501"
    to_address = "0xAcec3A6d871C25F591aBd4fC24054e524BBbF794"
    data = {"key": "value"}

    # First transaction with timestamp 1000
    tx1_hash = transactions_processor.insert_transaction(
        from_address,
        to_address,
        {"key": "value1"},
        1.0,
        1,
        0,
        True,
        3,
        transaction_hash=f"0x{'3' * 64}",
    )
    transactions_processor.session.commit()
    assert transactions_processor.get_highest_timestamp() == 0
    transactions_processor.set_transaction_timestamp_awaiting_finalization(
        tx1_hash, 1000
    )

    # Second transaction with timestamp 2000
    tx2_hash = transactions_processor.insert_transaction(
        from_address,
        to_address,
        {"key": "value2"},
        2.0,
        1,
        1,
        True,
        3,
        transaction_hash=f"0x{'4' * 64}",
    )
    transactions_processor.set_transaction_timestamp_awaiting_finalization(
        tx2_hash, 2000
    )

    # Third transaction with no timestamp (should be ignored)
    transactions_processor.insert_transaction(
        from_address,
        to_address,
        {"key": "value3"},
        3.0,
        1,
        2,
        True,
        3,
        transaction_hash=f"0x{'5' * 64}",
    )

    transactions_processor.session.commit()

    # Should return the highest timestamp (2000)
    assert transactions_processor.get_highest_timestamp() == 2000


def test_insert_transaction_duplicate_hash_returns_existing(
    transactions_processor: TransactionsProcessor,
):
    """Test that inserting a transaction with duplicate hash returns existing hash
    instead of raising UniqueViolation error (fixes GENLAYER-STUDIO-12).
    """
    from_address = "0x9F0e84243496AcFB3Cd99D02eA59673c05901501"
    to_address = "0xAcec3A6d871C25F591aBd4fC24054e524BBbF794"
    data = {"key": "value"}
    duplicate_hash = f"0x{'d' * 64}"

    # Insert first transaction
    first_result = transactions_processor.insert_transaction(
        from_address,
        to_address,
        data,
        1.0,
        1,
        0,
        True,
        3,
        transaction_hash=duplicate_hash,
    )
    transactions_processor.session.commit()

    assert first_result == duplicate_hash

    # Insert second transaction with same hash - should return existing hash, not error
    second_result = transactions_processor.insert_transaction(
        from_address,
        to_address,
        {"key": "different_value"},  # Different data
        2.0,  # Different value
        1,
        1,  # Different nonce
        True,
        3,
        transaction_hash=duplicate_hash,  # Same hash
    )

    # Should return the same hash without raising an error
    assert second_result == duplicate_hash

    # Session should still be usable (not in pending rollback state)
    transactions_processor.session.commit()

    # Verify only one transaction exists with this hash
    tx = transactions_processor.get_transaction_by_hash(duplicate_hash)
    assert tx is not None
    assert tx["data"] == data  # Original data, not the second attempt's data


def test_transaction_admission_lock_serializes_duplicate_workers(engine):
    session_factory = sessionmaker(bind=engine)
    first_session = session_factory()
    second_session = session_factory()
    first = TransactionsProcessor(first_session)
    second = TransactionsProcessor(second_session)
    transaction_hash = "0x" + "ab" * 32
    entered = threading.Event()
    acquired = threading.Event()

    first.lock_transaction_admission(transaction_hash)

    def acquire_second():
        entered.set()
        second.lock_transaction_admission(transaction_hash)
        acquired.set()

    worker = threading.Thread(target=acquire_second, daemon=True)
    worker.start()
    assert entered.wait(1)
    assert not acquired.wait(0.1)

    first_session.commit()
    assert acquired.wait(2)

    second_session.rollback()
    worker.join(timeout=2)
    first_session.close()
    second_session.close()


def test_pending_recipient_lock_serializes_child_admission_workers(engine):
    session_factory = sessionmaker(bind=engine)
    first_session = session_factory()
    second_session = session_factory()
    first = TransactionsProcessor(first_session)
    second = TransactionsProcessor(second_session)
    recipient = "0xAcec3A6d871C25F591aBd4fC24054e524BBbF794"
    entered = threading.Event()
    acquired = threading.Event()

    first.lock_pending_recipients([recipient])

    def acquire_second():
        entered.set()
        second.lock_pending_recipients([recipient.lower()])
        acquired.set()

    worker = threading.Thread(target=acquire_second, daemon=True)
    worker.start()
    assert entered.wait(1)
    assert not acquired.wait(0.1)

    first_session.commit()
    assert acquired.wait(2)

    second_session.rollback()
    worker.join(timeout=2)
    first_session.close()
    second_session.close()


def test_ghost_factory_state_is_transactional_and_counts_all_admitted_deploys(engine):
    session_factory = sessionmaker(bind=engine)
    first_session = session_factory()
    observer_session = session_factory()
    first = TransactionsProcessor(first_session)
    observer = TransactionsProcessor(observer_session)
    ghost = "0x0aD72A9a303bDF888d3bf7d76e3568248a353199"

    first.lock_ghost_factory()
    assert first.get_successful_ghost_creation_count() == 0
    first.insert_transaction(
        from_address="0x9F0e84243496AcFB3Cd99D02eA59673c05901501",
        to_address=ghost,
        data={"contract_address": ghost},
        value=0,
        type=1,
        nonce=0,
        leader_only=False,
        config_rotation_rounds=0,
        transaction_hash="0x" + ("cd" * 32),
        commit=False,
    )

    assert first.is_genvm_contract_address(ghost) is True
    assert first.get_successful_ghost_creation_count() == 1
    assert observer.is_genvm_contract_address(ghost) is False
    assert observer.get_successful_ghost_creation_count() == 0

    first_session.commit()
    observer_session.expire_all()
    assert observer.is_genvm_contract_address(ghost) is True
    assert observer.get_successful_ghost_creation_count() == 1

    observer_session.rollback()
    first_session.close()
    observer_session.close()


def test_evm_envelope_ledger_enforces_nonce_and_replays_prior_result(engine):
    session_factory = sessionmaker(bind=engine)
    session = session_factory()
    processor = TransactionsProcessor(session)
    sender = "0x9F0e84243496AcFB3Cd99D02eA59673c05901501"
    first_hash = "0x" + ("e1" * 32)
    first_result = "0x" + ("a1" * 32)

    assert processor.begin_evm_envelope(first_hash, sender, 0) is None
    processor.record_evm_envelope(first_hash, sender, 0, first_result)
    session.commit()

    assert processor.get_transaction_count(sender) == 1
    assert processor.get_transaction_count(sender.lower()) == 1
    assert session.get(EvmEnvelope, first_hash).from_address == sender.lower()
    assert processor.begin_evm_envelope(first_hash, sender, 0) == first_result
    session.rollback()

    with pytest.raises(ValueError, match=r"NonceTooLow\(expected=1,actual=0\)"):
        processor.begin_evm_envelope("0x" + ("e2" * 32), sender, 0)
    session.rollback()
    with pytest.raises(ValueError, match=r"NonceTooHigh\(expected=1,actual=2\)"):
        processor.begin_evm_envelope("0x" + ("e3" * 32), sender, 2)
    session.rollback()

    second_hash = "0x" + ("e4" * 32)
    assert processor.begin_evm_envelope(second_hash, sender, 1) is None
    processor.record_evm_envelope(second_hash, sender, 1, second_hash)
    session.commit()
    assert processor.get_transaction_count(sender) == 2
    session.close()


def test_reverted_evm_envelope_is_durable_and_consumes_nonce(engine):
    session_factory = sessionmaker(bind=engine)
    with session_factory() as session:
        processor = TransactionsProcessor(session)
        sender = "0x8F0e84243496AcFB3Cd99D02eA59673c05901501"
        destination = "0xb7278A61aa25c888815aFC32Ad3cC52fF24fE575"
        envelope_hash = "0x" + ("ea" * 32)

        assert processor.begin_evm_envelope(envelope_hash, sender, 0) is None
        processor.record_evm_envelope(
            envelope_hash,
            sender,
            0,
            envelope_hash,
            to_address=destination,
            success=False,
            error="NonPayableCall",
        )
        session.commit()

        envelope = processor.get_evm_envelope(envelope_hash)
        assert envelope is not None
        assert envelope.success is False
        assert envelope.to_address == destination.lower()
        assert envelope.error == "NonPayableCall"
        assert processor.get_transaction_count(sender) == 1
        assert processor.begin_evm_envelope(envelope_hash, sender, 0) == envelope_hash


def test_concurrent_identical_evm_envelope_is_recorded_once(engine):
    from concurrent.futures import ThreadPoolExecutor

    session_factory = sessionmaker(bind=engine)
    sender = "0x9F0e84243496AcFB3Cd99D02eA59673c05901501"
    envelope_hash = "0x" + ("e5" * 32)
    result_hash = "0x" + ("a5" * 32)
    barrier = threading.Barrier(2)

    def submit() -> str:
        with session_factory() as session:
            processor = TransactionsProcessor(session)
            barrier.wait()
            prior = processor.begin_evm_envelope(envelope_hash, sender, 0)
            if prior is not None:
                session.rollback()
                return prior
            processor.record_evm_envelope(
                envelope_hash,
                sender,
                0,
                result_hash,
            )
            session.commit()
            return result_hash

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _index: submit(), range(2)))

    assert results == [result_hash, result_hash]
    with session_factory() as session:
        assert session.query(EvmEnvelope).count() == 1
        assert TransactionsProcessor(session).get_transaction_count(sender) == 1


def test_same_timestamp_child_issued_slot_selects_previous_transaction(engine):
    session_factory = sessionmaker(bind=engine)
    with session_factory() as session:
        processor = TransactionsProcessor(session)
        sender = "0x9F0e84243496AcFB3Cd99D02eA59673c05901501"
        recipient = "0xAcec3A6d871C25F591aBd4fC24054e524BBbF794"
        first_hash = "0x" + ("e6" * 32)
        second_hash = "0x" + ("e7" * 32)
        for tx_hash, nonce in ((first_hash, 3), (second_hash, 4)):
            processor.insert_transaction(
                from_address=sender,
                to_address=recipient,
                data={"calldata": "0x"},
                value=0,
                type=2,
                nonce=nonce,
                leader_only=False,
                config_rotation_rounds=0,
                transaction_hash=tx_hash,
                commit=False,
            )
        session.commit()

        first = session.get(Transactions, first_hash)
        second = session.get(Transactions, second_hash)
        assert first.created_at == second.created_at
        previous = processor.get_previous_transaction(second_hash)
        assert previous is not None
        assert previous["hash"] == first_hash


def test_same_timestamp_child_issued_slot_orders_prior_external_freeze(engine):
    session_factory = sessionmaker(bind=engine)
    with session_factory() as session:
        processor = TransactionsProcessor(session)
        sender = "0x9F0e84243496AcFB3Cd99D02eA59673c05901501"
        recipient = "0xAcec3A6d871C25F591aBd4fC24054e524BBbF794"
        first_hash = "0x" + ("e8" * 32)
        second_hash = "0x" + ("e9" * 32)
        for tx_hash, nonce in ((first_hash, 3), (second_hash, 4)):
            processor.insert_transaction(
                from_address=sender,
                to_address=recipient,
                data={"calldata": "0x"},
                value=0,
                type=2,
                nonce=nonce,
                leader_only=False,
                config_rotation_rounds=0,
                transaction_hash=tx_hash,
                commit=False,
            )
        first = session.get(Transactions, first_hash)
        second = session.get(Transactions, second_hash)
        first.status = TransactionStatus.ACCEPTED
        second.status = TransactionStatus.ACCEPTED
        first.consensus_data = {
            "leader_receipt": [
                {
                    "execution_result": ExecutionResultStatus.SUCCESS.value,
                    "pending_transactions": [
                        {
                            "is_eth_send": True,
                            "on": "finalized",
                            "value": 6,
                        }
                    ],
                }
            ]
        }
        second.consensus_data = {"leader_receipt": []}
        session.commit()
        assert first.created_at == second.created_at

        def context(tx_hash):
            return SimpleNamespace(
                transaction=SimpleNamespace(hash=tx_hash, to_address=recipient),
                transactions_processor=processor,
            )

        assert _external_message_pending_freeze_total(context(second_hash)) == 6
        assert _external_message_pending_freeze_total(context(first_hash)) == 0


def test_pending_queue_count_includes_active_head_but_not_decided_rows(
    transactions_processor: TransactionsProcessor,
):
    recipient = "0xAcec3A6d871C25F591aBd4fC24054e524BBbF794"
    pending_hash = _make_tx(transactions_processor, to_address=recipient, nonce=10)
    active_hash = _make_tx(transactions_processor, to_address=recipient, nonce=11)
    decided_hash = _make_tx(transactions_processor, to_address=recipient, nonce=12)
    transactions_processor.update_transaction_status(
        active_hash, TransactionStatus.COMMITTING
    )
    transactions_processor.update_transaction_status(
        decided_hash, TransactionStatus.ACCEPTED
    )

    assert (
        transactions_processor.get_pending_transaction_count_for_address(recipient) == 2
    )
    assert pending_hash is not None


def test_ancestor_rewind_clears_descendant_attempt_state(
    transactions_processor: TransactionsProcessor, session
):
    tx_hash = _make_tx(transactions_processor, nonce=13)
    session.execute(
        text(
            """
            UPDATE transactions
            SET status = CAST('ACCEPTED' AS transaction_status),
                consensus_data = CAST('{"votes":{"0x1":"agree"}}' AS jsonb),
                consensus_history = CAST('{"consensus_results":[{"consensus_round":"Accepted"}]}' AS jsonb),
                contract_snapshot = CAST('{"states":{}}' AS jsonb),
                appealed = true,
                appeal_failed = 2,
                appeal_undetermined = true,
                appeal_leader_timeout = true,
                appeal_validators_timeout = true,
                timestamp_appeal = 123,
                appeal_processing_time = 5,
                timestamp_awaiting_finalization = 456,
                last_vote_timestamp = 789,
                rotation_count = 3,
                leader_timeout_validators = CAST('[]' AS jsonb),
                blocked_at = NOW(),
                worker_id = 'stale-worker'
            WHERE hash = :hash
            """
        ),
        {"hash": tx_hash},
    )
    session.commit()

    replacement_data = {"fee_accounting": {"message_fee_budget": 7}}
    transactions_processor.reset_transaction_for_recomputation(
        tx_hash,
        replacement_data,
    )
    reset = transactions_processor.get_transaction_by_hash(tx_hash)

    assert reset["status"] == TransactionStatus.PENDING.value
    assert reset["data"] == replacement_data
    assert reset["consensus_data"] is None
    assert reset["consensus_history"] == {}
    assert reset["contract_snapshot"] is None
    assert reset["appealed"] is False
    assert reset["appeal_failed"] == 0
    assert reset["appeal_undetermined"] is False
    assert reset["appeal_leader_timeout"] is False
    assert reset["appeal_validators_timeout"] is False
    assert reset["timestamp_appeal"] is None
    assert reset["appeal_processing_time"] == 0
    assert reset["timestamp_awaiting_finalization"] is None
    # The legacy public parser stringifies this nullable timestamp.
    assert reset["last_vote_timestamp"] == "None"
    assert reset["rotation_count"] == 0
    assert reset["leader_timeout_validators"] is None
    reset_row = session.get(Transactions, tx_hash)
    assert reset_row is not None
    assert reset_row.blocked_at is None
    assert reset_row.worker_id is None


def test_get_transaction_by_hash_exposes_value_credited(
    transactions_processor: TransactionsProcessor, session
):
    """Regression test for the silent double-credit bug.

    `_parse_transaction_data` must include `value_credited` in its returned
    dict. Without it, the idempotency guard in `execute_transfer`
    (`backend/consensus/base.py` — `if existing_tx.get("value_credited"): ...`)
    silently sees None for every tx and credits SEND recipients twice.

    The originating bug: PR #1582 added `credit_tx_value_once` to
    `sim_fundAccount`. PR #1600 added the guard in `execute_transfer` to
    prevent the consensus worker from re-crediting. But the parsed-tx dict
    never exposed `value_credited`, so the guard never fired.
    Symptom: integration `test_accounts_funding` saw balance=2000 after
    funding 1000.
    """
    tx_hash = _make_tx(transactions_processor)

    # Default value_credited is False at insert.
    tx = transactions_processor.get_transaction_by_hash(tx_hash)
    assert "value_credited" in tx, (
        "value_credited missing from get_transaction_by_hash result — "
        "execute_transfer's idempotency guard will silently fail and "
        "double-credit SEND recipients (regression of PR #1600)."
    )
    assert tx["value_credited"] is False

    # After credit_tx_value_once, the field must reflect true.
    session.execute(
        text("UPDATE transactions SET value_credited = true WHERE hash = :h"),
        {"h": tx_hash},
    )
    session.commit()
    tx = transactions_processor.get_transaction_by_hash(tx_hash)
    assert tx["value_credited"] is True


def _insert_tx_with_consensus_history(session, tp, consensus_history_sql, suffix):
    """Insert a transaction then force consensus_history to a specific SQL value."""
    tx_hash = tp.insert_transaction(
        "0x9F0e84243496AcFB3Cd99D02eA59673c05901501",
        "0xAcec3A6d871C25F591aBd4fC24054e524BBbF794",
        {"key": "value"},
        1.0,
        1,
        0,
        True,
        3,
        transaction_hash=f"0x{suffix * 64}",
    )
    session.commit()
    session.execute(
        text(
            f"UPDATE transactions SET consensus_history = {consensus_history_sql} WHERE hash = :hash"
        ),
        {"hash": tx_hash},
    )
    session.commit()
    return tx_hash


class TestConsensusHistoryJsonbEdgeCases:
    """Regression tests for jsonb_set on consensus_history with non-object values.

    In prod, consensus_history can be SQL NULL (no default in model) or JSONB
    null (a valid JSONB scalar). COALESCE only catches SQL NULL, so jsonb_set
    on JSONB null crashes with "cannot set path in scalar".
    """

    def test_update_transaction_status_with_sql_null(
        self, transactions_processor, session
    ):
        tx_hash = _insert_tx_with_consensus_history(
            session, transactions_processor, "NULL", "a"
        )
        transactions_processor.update_transaction_status(
            tx_hash, TransactionStatus.PROPOSING
        )
        tx = transactions_processor.get_transaction_by_hash(tx_hash)
        assert tx["status"] == TransactionStatus.PROPOSING.value

    def test_update_transaction_status_with_jsonb_null(
        self, transactions_processor, session
    ):
        tx_hash = _insert_tx_with_consensus_history(
            session, transactions_processor, "'null'::jsonb", "b"
        )
        transactions_processor.update_transaction_status(
            tx_hash, TransactionStatus.PROPOSING
        )
        tx = transactions_processor.get_transaction_by_hash(tx_hash)
        assert tx["status"] == TransactionStatus.PROPOSING.value

    def test_update_transaction_status_with_empty_object(
        self, transactions_processor, session
    ):
        tx_hash = _insert_tx_with_consensus_history(
            session, transactions_processor, "'{}'::jsonb", "c"
        )
        transactions_processor.update_transaction_status(
            tx_hash, TransactionStatus.PROPOSING
        )
        tx = transactions_processor.get_transaction_by_hash(tx_hash)
        assert tx["status"] == TransactionStatus.PROPOSING.value
        assert "PROPOSING" in tx["consensus_history"]["current_status_changes"]

    def test_add_state_timestamp_with_sql_null(self, transactions_processor, session):
        tx_hash = _insert_tx_with_consensus_history(
            session, transactions_processor, "NULL", "e"
        )
        transactions_processor.add_state_timestamp(tx_hash, "PENDING")
        tx = transactions_processor.get_transaction_by_hash(tx_hash)
        assert "PENDING" in tx["consensus_history"]["current_monitoring"]

    def test_add_state_timestamp_with_jsonb_null(self, transactions_processor, session):
        tx_hash = _insert_tx_with_consensus_history(
            session, transactions_processor, "'null'::jsonb", "f"
        )
        transactions_processor.add_state_timestamp(tx_hash, "PENDING")
        tx = transactions_processor.get_transaction_by_hash(tx_hash)
        assert "PENDING" in tx["consensus_history"]["current_monitoring"]

    def test_add_state_timestamp_with_empty_object(
        self, transactions_processor, session
    ):
        tx_hash = _insert_tx_with_consensus_history(
            session, transactions_processor, "'{}'::jsonb", "g"
        )
        transactions_processor.add_state_timestamp(tx_hash, "PROPOSING")
        tx = transactions_processor.get_transaction_by_hash(tx_hash)
        assert "PROPOSING" in tx["consensus_history"]["current_monitoring"]


# ---------------------------------------------------------------------------
# Mock Receipt for update_consensus_history tests
# ---------------------------------------------------------------------------


class _MockReceipt:
    def to_dict(self, strip_contract_state=False):
        return {
            "vote": "agree",
            "result": "AG9r",  # base64 of b'\x00ok' — _process_messages decodes result[0] as kind
            "node_config": {"address": "0xaAaAaAaaAaAaAaaAaAAAAAAAAaaaAaAaAaaAaaAa"},
        }


# ---------------------------------------------------------------------------
# New comprehensive tests
# ---------------------------------------------------------------------------


class TestTransactionStatusUpdates:
    def test_update_status_pending_to_proposing(self, tp):
        tx_hash = _make_tx(tp)
        tp.update_transaction_status(tx_hash, TransactionStatus.PROPOSING)
        tx = tp.get_transaction_by_hash(tx_hash)
        assert tx["status"] == TransactionStatus.PROPOSING.value

    def test_update_status_records_in_consensus_history(self, tp):
        tx_hash = _make_tx(tp)
        tp.update_transaction_status(tx_hash, TransactionStatus.PROPOSING)
        tp.session.expire_all()
        tx = tp.get_transaction_by_hash(tx_hash)
        changes = tx["consensus_history"]["current_status_changes"]
        assert changes == ["PENDING", "PROPOSING"]

    def test_update_status_appends_to_existing_status_changes(self, tp):
        tx_hash = _make_tx(tp)
        tp.update_transaction_status(tx_hash, TransactionStatus.PROPOSING)
        tp.update_transaction_status(tx_hash, TransactionStatus.COMMITTING)
        tp.session.expire_all()
        tx = tp.get_transaction_by_hash(tx_hash)
        changes = tx["consensus_history"]["current_status_changes"]
        assert changes == ["PENDING", "PROPOSING", "COMMITTING"]


class TestConsensusHistory:
    def test_update_consensus_history_empty_initial(self, tp, session):
        tx_hash = _make_tx(tp)
        tp.update_consensus_history(
            tx_hash,
            ConsensusRound.ACCEPTED,
            [_MockReceipt()],
            [],
        )
        tp.session.expire_all()
        tx = tp.get_transaction_by_hash(tx_hash)
        results = tx["consensus_history"]["consensus_results"]
        assert len(results) == 1
        assert results[0]["consensus_round"] == ConsensusRound.ACCEPTED.value
        assert results[0]["leader_result"] is not None
        assert results[0]["validator_results"] == []

    def test_update_consensus_history_appends_rounds(self, tp, session):
        tx_hash = _make_tx(tp)
        tp.update_consensus_history(
            tx_hash, ConsensusRound.ACCEPTED, [_MockReceipt()], []
        )
        tp.update_consensus_history(
            tx_hash, ConsensusRound.LEADER_ROTATION, [_MockReceipt()], [_MockReceipt()]
        )
        tp.session.expire_all()
        tx = tp.get_transaction_by_hash(tx_hash)
        results = tx["consensus_history"]["consensus_results"]
        assert len(results) == 2
        assert results[1]["consensus_round"] == ConsensusRound.LEADER_ROTATION.value

    def test_reset_consensus_history(self, tp):
        tx_hash = _make_tx(tp)
        tp.update_transaction_status(tx_hash, TransactionStatus.PROPOSING)
        tp.reset_consensus_history(tx_hash)
        tp.session.expire_all()
        tx = tp.get_transaction_by_hash(tx_hash)
        assert tx["consensus_history"] == {}


class TestTransactionResult:
    def test_set_transaction_result(self, tp):
        tx_hash = _make_tx(tp)
        tp.set_transaction_result(tx_hash, {"result": "success"})
        tp.session.expire_all()
        tx = tp.get_transaction_by_hash(tx_hash)
        assert tx["consensus_data"]["result"] == "success"

    def test_set_transaction_result_overwrites(self, tp):
        tx_hash = _make_tx(tp)
        tp.set_transaction_result(tx_hash, {"result": "first"})
        tp.set_transaction_result(tx_hash, {"result": "second"})
        tp.session.expire_all()
        tx = tp.get_transaction_by_hash(tx_hash)
        assert tx["consensus_data"]["result"] == "second"


class TestTransactionTimestamps:
    def test_set_timestamp_awaiting_finalization(self, tp):
        tx_hash = _make_tx(tp)
        tp.set_transaction_timestamp_awaiting_finalization(tx_hash, 12345)
        tp.session.commit()
        tp.session.expire_all()
        tx = tp.get_transaction_by_hash(tx_hash)
        assert tx["timestamp_awaiting_finalization"] == 12345

    def test_get_highest_timestamp_ignores_null(self, tp):
        tx1 = _make_tx(tp)
        tx2 = _make_tx(tp)
        tp.set_transaction_timestamp_awaiting_finalization(tx1, 9999)
        tp.session.commit()
        # tx2 has no timestamp set
        assert tp.get_highest_timestamp() == 9999


class TestTransactionAppeal:
    def test_set_transaction_appeal_fields(self, tp):
        tx_hash = _make_tx(tp)
        # Must be in appealable status for appeal=True to take effect
        tp.update_transaction_status(tx_hash, TransactionStatus.ACCEPTED)
        tp.set_transaction_appeal(tx_hash, True)
        tp.session.expire_all()
        tx = tp.get_transaction_by_hash(tx_hash)
        assert tx["appealed"] is True
        assert tx["timestamp_appeal"] is not None

    def test_set_transaction_appeal_failed(self, tp):
        tx_hash = _make_tx(tp)
        tp.set_transaction_appeal_failed(tx_hash, 2)
        tp.session.expire_all()
        tx = tp.get_transaction_by_hash(tx_hash)
        assert tx["appeal_failed"] == 2

    def test_set_transaction_appeal_validators_timeout(self, tp):
        tx_hash = _make_tx(tp)
        tp.set_transaction_appeal_validators_timeout(tx_hash, True)
        tp.session.expire_all()
        tx = tp.get_transaction_by_hash(tx_hash)
        assert tx["appeal_validators_timeout"] is True


class TestStateTimestamp:
    def test_add_state_timestamp_new_key(self, tp):
        tx_hash = _make_tx(tp)
        tp.add_state_timestamp(tx_hash, "PROPOSING")
        tp.session.expire_all()
        tx = tp.get_transaction_by_hash(tx_hash)
        monitoring = tx["consensus_history"]["current_monitoring"]
        assert "PROPOSING" in monitoring
        assert isinstance(monitoring["PROPOSING"], float)

    def test_add_state_timestamp_overwrites(self, tp):
        tx_hash = _make_tx(tp)
        tp.add_state_timestamp(tx_hash, "PROPOSING")
        tp.session.expire_all()
        tx1 = tp.get_transaction_by_hash(tx_hash)
        ts1 = tx1["consensus_history"]["current_monitoring"]["PROPOSING"]

        import time

        time.sleep(0.05)  # ensure different timestamp

        tp.add_state_timestamp(tx_hash, "PROPOSING")
        tp.session.expire_all()
        tx2 = tp.get_transaction_by_hash(tx_hash)
        ts2 = tx2["consensus_history"]["current_monitoring"]["PROPOSING"]
        assert ts2 >= ts1


class TestGetTransactions:
    def test_get_transaction_by_hash(self, tp):
        tx_hash = _make_tx(tp, value=42.0)
        tx = tp.get_transaction_by_hash(tx_hash)
        assert tx is not None
        assert tx["hash"] == tx_hash
        assert tx["from_address"] == "0x9F0e84243496AcFB3Cd99D02eA59673c05901501"
        assert tx["value"] == 42.0

    def test_get_transaction_by_hash_not_found(self, tp):
        result = tp.get_transaction_by_hash("0x" + "ff" * 32)
        assert result is None

    def test_transaction_slot_is_recipient_scoped_and_excludes_send_rows(self, tp):
        recipient = "0xAcec3A6d871C25F591aBd4fC24054e524BBbF794"
        other_recipient = "0x1111111111111111111111111111111111111111"
        first = _make_tx(tp, to_address=recipient, type=TransactionType.RUN_CONTRACT)
        _make_tx(tp, to_address=recipient, type=TransactionType.SEND)
        other = _make_tx(
            tp, to_address=other_recipient, type=TransactionType.RUN_CONTRACT
        )
        second = _make_tx(tp, to_address=recipient, type=TransactionType.RUN_CONTRACT)

        assert tp.get_transaction_by_hash(first)["tx_slot"] == "0"
        assert tp.get_transaction_by_hash(other)["tx_slot"] == "0"
        assert tp.get_transaction_by_hash(second)["tx_slot"] == "1"

    def test_transaction_slot_counts_lowercase_and_checksum_rows_together(self, tp):
        recipient = "0xAcec3A6d871C25F591aBd4fC24054e524BBbF794"
        first = _make_tx(tp, to_address=recipient, type=TransactionType.RUN_CONTRACT)
        second = _make_tx(
            tp, to_address=recipient.lower(), type=TransactionType.RUN_CONTRACT
        )
        third = _make_tx(tp, to_address=recipient, type=TransactionType.RUN_CONTRACT)

        assert tp.get_transaction_by_hash(first)["tx_slot"] == "0"
        assert tp.get_transaction_by_hash(second)["tx_slot"] == "1"
        assert tp.get_transaction_by_hash(third)["tx_slot"] == "2"

    def test_transaction_slot_lookup_does_not_lowercase_the_column(self, tp):
        tx_hash = _make_tx(tp, type=TransactionType.RUN_CONTRACT)
        statements = []

        def record(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        bind = tp.session.get_bind()
        event.listen(bind, "before_cursor_execute", record)
        try:
            tp.get_transaction_by_hash(tx_hash)
        finally:
            event.remove(bind, "before_cursor_execute", record)

        slot_queries = [s for s in statements if "queue_order <" in s]
        assert slot_queries
        assert all("lower(" not in s.lower() for s in slot_queries)

    def test_get_transactions_for_address(self, tp):
        addr_a = "0xAcec3A6d871C25F591aBd4fC24054e524BBbF794"
        addr_b = "0x1111111111111111111111111111111111111111"
        _make_tx(tp, to_address=addr_a)
        _make_tx(tp, to_address=addr_a)
        _make_tx(tp, to_address=addr_b)
        txs = tp.get_transactions_for_address(addr_a, TransactionAddressFilter.TO)
        assert len(txs) == 2
        for t in txs:
            assert t["to_address"] == addr_a


class TestContractSnapshot:
    def test_set_transaction_contract_snapshot(self, tp):
        tx_hash = _make_tx(tp)
        snapshot = {"state": "deployed", "code": "abc"}
        tp.set_transaction_contract_snapshot(tx_hash, snapshot)
        tp.session.expire_all()
        tx = tp.get_transaction_by_hash(tx_hash)
        assert tx["contract_snapshot"] == snapshot

    def test_get_transaction_by_hash_can_skip_contract_snapshot(self, tp):
        tx_hash = _make_tx(tp)
        snapshot = {"state": "deployed", "code": "abc"}
        tp.set_transaction_contract_snapshot(tx_hash, snapshot)
        tp.session.expire_all()

        tx = tp.get_transaction_by_hash(tx_hash, include_contract_snapshot=False)

        assert tx is not None
        assert tx["hash"] == tx_hash
        assert "contract_snapshot" not in tx

    def test_skip_contract_snapshot_does_not_hydrate_archive(self, session):
        class FakeArchive:
            def __init__(self):
                self.calls = []

            def load_snapshot(self, session, tx_hash):
                self.calls.append((session, tx_hash))
                return {"state": "archived"}

        archive = FakeArchive()
        tp = TransactionsProcessor(session, snapshot_archive=archive)
        tx_hash = _make_tx(tp)
        tp.session.expire_all()

        tx = tp.get_transaction_by_hash(tx_hash, include_contract_snapshot=False)

        assert tx is not None
        assert "contract_snapshot" not in tx
        assert archive.calls == []


class TestRotationCount:
    def test_increase_transaction_rotation_count(self, tp, session):
        tx_hash = _make_tx(tp)
        tp.increase_transaction_rotation_count(tx_hash)
        tp.session.expire_all()
        row = session.execute(
            text("SELECT rotation_count FROM transactions WHERE hash = :h"),
            {"h": tx_hash},
        ).one()
        assert row[0] == 1

    def test_reset_transaction_rotation_count(self, tp, session):
        tx_hash = _make_tx(tp)
        tp.increase_transaction_rotation_count(tx_hash)
        tp.reset_transaction_rotation_count(tx_hash)
        tp.session.expire_all()
        row = session.execute(
            text("SELECT rotation_count FROM transactions WHERE hash = :h"),
            {"h": tx_hash},
        ).one()
        assert row[0] == 0

    def test_reset_transaction_rotation_count_commits(self, tp, session):
        tx_hash = _make_tx(tp)
        tp.increase_transaction_rotation_count(tx_hash)
        tp.reset_transaction_rotation_count(tx_hash)

        other = session.get_bind().connect()
        try:
            row = other.execute(
                text("SELECT rotation_count FROM transactions WHERE hash = :h"),
                {"h": tx_hash},
            ).one()
        finally:
            other.close()
        assert row[0] == 0
