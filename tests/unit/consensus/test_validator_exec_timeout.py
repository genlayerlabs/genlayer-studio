import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from backend.consensus import base as consensus
from backend.consensus.base import (
    CommittingState,
    LeaderTimeoutState,
    ProposingState,
    RevealingState,
)
from backend.consensus.effects import (
    SetTransactionResultEffect,
    UpdateConsensusHistoryEffect,
)
from backend.database_handler.types import ConsensusData
from backend.domain.types import TransactionExecutionMode
from backend.node.genvm.error_codes import GenVMInternalError, GenVMErrorCode
from backend.node.genvm.origin.host_fns import ResultCode
from backend.node.types import ExecutionMode, ExecutionResultStatus, Receipt, Vote
from backend.protocol_rpc.fees import FEE_ACCOUNTING_KEY


class _MessageHandler:
    def send_message(self, *_args, **_kwargs):
        return None


def _make_receipt(address: str, vote: Vote) -> Receipt:
    return Receipt(
        result=bytes([ResultCode.RETURN]) + b"ok",
        calldata=b"",
        gas_used=0,
        mode=ExecutionMode.VALIDATOR,
        contract_state={},
        node_config={"address": address},
        execution_result=ExecutionResultStatus.SUCCESS,
        vote=vote,
        genvm_result={"raw_error": {"fatal": False}},
    )


def _snapshot_node(address: str) -> SimpleNamespace:
    validator = MagicMock()
    validator.to_dict.return_value = {"address": address}
    return SimpleNamespace(validator=validator)


@pytest.fixture
def receipt_round(monkeypatch):
    executor = MagicMock(execute=AsyncMock())
    monkeypatch.setattr(consensus, "EffectExecutor", MagicMock(return_value=executor))
    context = SimpleNamespace(
        transaction=SimpleNamespace(
            hash="tx-hash",
            data={},
            execution_mode="NORMAL",
            consensus_history={},
            config_rotation_rounds=1,
            appealed=False,
            appeal_validators_timeout=False,
            appeal_leader_timeout=False,
            appeal_undetermined=False,
            appeal_failed=0,
        ),
        consensus_data=ConsensusData(votes={}, leader_receipt=[], validators=[]),
        votes={},
        rotation_count=0,
        active_fee_round=0,
        transactions_processor=MagicMock(),
        consensus_service=MagicMock(),
        msg_handler=_MessageHandler(),
        validators_snapshot=SimpleNamespace(nodes=[]),
        remaining_validators=[],
    )
    context.transactions_processor.get_transaction_by_hash.return_value = {
        "consensus_history": {}
    }
    return context, executor


@pytest.mark.asyncio
async def test_rotation_replaces_leader_receipt_pair(receipt_round, monkeypatch):
    context, executor = receipt_round
    old_execution = _make_receipt("old-leader", Vote.DISAGREE)
    old_execution.mode = ExecutionMode.LEADER
    old_validation = _make_receipt("old-leader", Vote.DISAGREE)
    context.consensus_data.leader_receipt = [old_execution]
    context.validation_results = [old_validation]
    monkeypatch.setattr(
        consensus.ConsensusAlgorithm,
        "add_new_validator",
        MagicMock(return_value=[{"address": "new-leader"}]),
    )

    proposing = await RevealingState().handle(context)
    assert isinstance(proposing, ProposingState)
    history_effect = next(
        effect
        for effect in executor.execute.await_args.args[0]
        if isinstance(effect, UpdateConsensusHistoryEffect)
    )
    assert history_effect.leader_receipt == [old_execution, old_validation]

    execution = _make_receipt("new-leader", Vote.AGREE)
    execution.mode = ExecutionMode.LEADER
    validation = _make_receipt("new-leader", Vote.AGREE)
    context.contract_snapshot = MagicMock()
    context.contract_snapshot_factory = MagicMock()
    context.genvm_manager = MagicMock()
    context.shared_decoded_value_cache = {}
    context.shared_contract_snapshot_cache = {}
    context.node_factory = MagicMock(
        return_value=SimpleNamespace(exec_transaction=AsyncMock(return_value=execution))
    )
    await proposing.handle(context)
    assert context.consensus_data.leader_receipt == [execution]

    context.validation_results = [validation]
    await RevealingState().handle(context)
    assert context.consensus_data.leader_receipt == [execution, validation]
    assert history_effect.leader_receipt == [old_execution, old_validation]


@pytest.mark.asyncio
async def test_validator_appeal_keeps_original_leader_receipt_pair(receipt_round):
    context, executor = receipt_round
    execution = _make_receipt("leader", Vote.AGREE)
    execution.mode = ExecutionMode.LEADER
    validation = _make_receipt("leader", Vote.AGREE)
    jury_receipt = _make_receipt("appeal-juror", Vote.DISAGREE)
    context.transaction.appealed = True
    context.transaction.consensus_data = ConsensusData(
        votes={"leader": Vote.AGREE.value},
        leader_receipt=[execution, validation],
        validators=[],
    )
    context.consensus_data.leader_receipt = (
        context.transaction.consensus_data.leader_receipt
    )
    context.validation_results = [jury_receipt]

    await RevealingState().handle(context)

    result_effect = next(
        effect
        for effect in executor.execute.await_args.args[0]
        if isinstance(effect, SetTransactionResultEffect)
    )
    assert result_effect.consensus_data_dict["leader_receipt"] == [
        execution.to_dict(strip_contract_state=True),
        validation.to_dict(strip_contract_state=True),
    ]
    assert context.consensus_data.validators == [jury_receipt]


@pytest.mark.asyncio
async def test_committing_times_out_hung_validator_without_blocking(monkeypatch):
    """Outer slot timeout now produces a terminal TIMEOUT vote, not fatal IDLE."""
    monkeypatch.setenv("CONSENSUS_VALIDATOR_EXEC_TIMEOUT_SECONDS", "0.05")

    transaction = SimpleNamespace(hash="tx-hash", data=None)

    tx_processor = MagicMock()
    tx_processor.add_state_timestamp = MagicMock()
    tx_processor.update_transaction_status = MagicMock()
    tx_processor.set_transaction_timestamp_last_vote = MagicMock()

    consensus_service = MagicMock()

    async def exec_hung(_transaction):
        await asyncio.sleep(0.2)
        return _make_receipt("validator-1", Vote.AGREE)

    async def exec_fast(_transaction):
        return _make_receipt("validator-2", Vote.AGREE)

    def node_factory(
        validator,
        _mode,
        _contract_snapshot,
        _leader_receipt,
        _msg_handler,
        _contract_snapshot_factory,
        _validators_snapshot,
        _timing_callback,
        _genvm_manager,
        _shared_decoded_value_cache,
        _shared_contract_snapshot_cache,
    ):
        if validator["address"] == "validator-1":
            return SimpleNamespace(exec_transaction=exec_hung)
        return SimpleNamespace(exec_transaction=exec_fast)

    context = SimpleNamespace(
        transaction=transaction,
        transactions_processor=tx_processor,
        msg_handler=_MessageHandler(),
        consensus_service=consensus_service,
        contract_processor=MagicMock(),
        node_factory=node_factory,
        contract_snapshot=MagicMock(),
        contract_snapshot_factory=MagicMock(),
        validators_snapshot=SimpleNamespace(
            nodes=[
                _snapshot_node("leader"),
                _snapshot_node("validator-1"),
                _snapshot_node("validator-2"),
            ]
        ),
        genvm_manager=MagicMock(),
        shared_decoded_value_cache={},
        shared_contract_snapshot_cache={},
        leader={"address": "leader"},
        remaining_validators=[
            {"address": "validator-1"},
            {"address": "validator-2"},
        ],
        consensus_data=ConsensusData(votes={}, leader_receipt=None, validators=[]),
        validation_results=[],
    )

    start = asyncio.get_running_loop().time()
    next_state = await CommittingState().handle(context)
    elapsed = asyncio.get_running_loop().time() - start

    assert next_state.__class__.__name__ == "RevealingState"
    assert elapsed <= 0.7

    votes = [r.vote for r in context.validation_results]
    assert votes.count(Vote.TIMEOUT) == 1
    assert votes.count(Vote.AGREE) == 1

    timeout_receipt = next(
        r for r in context.validation_results if r.vote == Vote.TIMEOUT
    )
    assert timeout_receipt.genvm_result is not None
    assert (
        timeout_receipt.genvm_result["error_code"] == "CONSENSUS_VALIDATOR_EXEC_TIMEOUT"
    )
    assert timeout_receipt.genvm_result["raw_error"]["causes"] == [
        "VALIDATOR_EXEC_TIMEOUT"
    ]
    assert timeout_receipt.genvm_result["raw_error"]["fatal"] is False

    timeout_timestamps = [
        call.args[1]
        for call in tx_processor.add_state_timestamp.call_args_list
        if "_TIMEOUT" in call.args[1]
    ]
    assert timeout_timestamps


def _make_context(
    *,
    validators: list[str],
    node_factory,
    snapshot_addresses: list[str] | None = None,
) -> SimpleNamespace:
    tx_processor = MagicMock()
    tx_processor.add_state_timestamp = MagicMock()
    tx_processor.update_transaction_status = MagicMock()
    tx_processor.set_transaction_timestamp_last_vote = MagicMock()

    return SimpleNamespace(
        transaction=SimpleNamespace(hash="tx-hash", data=None),
        transactions_processor=tx_processor,
        msg_handler=_MessageHandler(),
        consensus_service=MagicMock(),
        contract_processor=MagicMock(),
        node_factory=node_factory,
        contract_snapshot=MagicMock(),
        contract_snapshot_factory=MagicMock(),
        validators_snapshot=SimpleNamespace(
            nodes=[
                _snapshot_node(address)
                for address in (snapshot_addresses or ["leader", *validators])
            ]
        ),
        genvm_manager=MagicMock(),
        shared_decoded_value_cache={},
        shared_contract_snapshot_cache={},
        leader={"address": "leader"},
        remaining_validators=[{"address": address} for address in validators],
        consensus_data=ConsensusData(votes={}, leader_receipt=None, validators=[]),
        validation_results=[],
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("role", ["leader", "validator"])
async def test_consensus_state_times_out_at_funded_allocation(monkeypatch, role):
    monkeypatch.setenv("CONSENSUS_FUNDED_EXEC_TIMEOUT_FLOOR_SECONDS", "1")
    monkeypatch.setenv("CONSENSUS_LEADER_EXEC_TIMEOUT_SECONDS", "5")
    monkeypatch.setenv("CONSENSUS_VALIDATOR_EXEC_TIMEOUT_SECONDS", "5")
    monkeypatch.setenv("GENLAYER_STUDIO_MIN_PROPOSE_TIMEUNITS", "1")
    monkeypatch.setenv("GENLAYER_STUDIO_MIN_COMMIT_TIMEUNITS", "1")
    started = asyncio.Event()
    cancelled = asyncio.Event()

    async def exec_hung(_transaction):
        started.set()
        try:
            await asyncio.Future()
        finally:
            cancelled.set()

    context = _make_context(
        validators=["validator-1"],
        node_factory=lambda *_args: SimpleNamespace(exec_transaction=exec_hung),
    )
    context.transaction.data = {
        FEE_ACCOUNTING_KEY: {
            "fees_distribution": {
                "leaderTimeunitsAllocation": 1 if role == "leader" else 4,
                "validatorTimeunitsAllocation": 1 if role == "validator" else 4,
            }
        }
    }
    if role == "leader":
        context.involved_validators = [context.leader]
        context.transaction.execution_mode = TransactionExecutionMode.NORMAL
        context.transaction.appeal_leader_timeout = False
        next_state = await asyncio.wait_for(ProposingState().handle(context), 3)
        assert isinstance(next_state, LeaderTimeoutState)
        [receipt] = context.consensus_data.leader_receipt
    else:
        await asyncio.wait_for(CommittingState().handle(context), 3)
        [receipt] = context.validation_results
        assert receipt.vote == Vote.TIMEOUT

    assert started.is_set()
    assert cancelled.is_set()
    assert receipt.processing_time == 1000
    assert (
        receipt.genvm_result["error_code"] == f"CONSENSUS_{role.upper()}_EXEC_TIMEOUT"
    )


@pytest.mark.asyncio
async def test_outer_timeout_does_not_trigger_replacement(monkeypatch):
    """Replacement is no longer driven by the outer timeout receipt's fatal flag."""
    monkeypatch.setenv("CONSENSUS_VALIDATOR_EXEC_TIMEOUT_SECONDS", "0.02")
    calls: list[str] = []

    async def exec_hung(_transaction):
        await asyncio.sleep(0.2)
        return _make_receipt("validator-1", Vote.AGREE)

    async def exec_replacement(_transaction):
        return _make_receipt("replacement", Vote.AGREE)

    def node_factory(validator, *_args):
        calls.append(validator["address"])
        if validator["address"] == "validator-1":
            return SimpleNamespace(exec_transaction=exec_hung)
        return SimpleNamespace(exec_transaction=exec_replacement)

    context = _make_context(
        validators=["validator-1"],
        snapshot_addresses=["leader", "validator-1", "replacement"],
        node_factory=node_factory,
    )

    await CommittingState().handle(context)

    assert "replacement" not in calls
    timeout_receipt = next(
        r
        for r in context.validation_results
        if r.node_config["address"] == "validator-1"
    )
    assert timeout_receipt.vote == Vote.TIMEOUT
    assert timeout_receipt.genvm_result["raw_error"]["fatal"] is False


@pytest.mark.asyncio
async def test_fatal_internal_error_still_replaces_within_slot(monkeypatch):
    """Fatal GenVM internal errors still use replacement validators within budget."""
    monkeypatch.setenv("CONSENSUS_VALIDATOR_EXEC_TIMEOUT_SECONDS", "1")
    calls: list[str] = []

    async def exec_validator(_transaction):
        raise GenVMInternalError(
            message="fatal",
            error_code=GenVMErrorCode.LLM_NO_PROVIDER,
            causes=["NO_PROVIDER_FOR_PROMPT"],
            is_fatal=True,
        )

    async def exec_replacement(_transaction):
        return _make_receipt("replacement", Vote.AGREE)

    def node_factory(validator, *_args):
        calls.append(validator["address"])
        if validator["address"] == "validator-1":
            return SimpleNamespace(exec_transaction=exec_validator)
        return SimpleNamespace(exec_transaction=exec_replacement)

    context = _make_context(
        validators=["validator-1"],
        snapshot_addresses=["leader", "validator-1", "replacement"],
        node_factory=node_factory,
    )

    await CommittingState().handle(context)

    assert calls == ["validator-1", "replacement"]
    assert context.validation_results[0].node_config["address"] == "replacement"
    assert context.validation_results[0].vote == Vote.AGREE


@pytest.mark.asyncio
async def test_quorum_short_circuits_pending_validators(monkeypatch):
    monkeypatch.setenv("CONSENSUS_VALIDATOR_EXEC_TIMEOUT_SECONDS", "1")

    async def exec_fast(_transaction, address: str):
        return _make_receipt(address, Vote.AGREE)

    async def exec_slow(_transaction):
        await asyncio.sleep(1)
        return _make_receipt("slow", Vote.DISAGREE)

    def node_factory(validator, *_args):
        if validator["address"] in {"validator-4", "validator-5"}:
            return SimpleNamespace(exec_transaction=exec_slow)
        return SimpleNamespace(
            exec_transaction=lambda transaction, address=validator[
                "address"
            ]: exec_fast(transaction, address)
        )

    context = _make_context(
        validators=[
            "validator-1",
            "validator-2",
            "validator-3",
            "validator-4",
            "validator-5",
        ],
        node_factory=node_factory,
    )

    start = asyncio.get_running_loop().time()
    await CommittingState().handle(context)
    elapsed = asyncio.get_running_loop().time() - start

    assert elapsed < 0.2
    assert len(context.validation_results) == 5
    votes = [result.vote for result in context.validation_results]
    assert votes.count(Vote.AGREE) == 3
    assert votes.count(Vote.IDLE) == 2


@pytest.mark.asyncio
async def test_no_quorum_replaces_timeout_slots_only(monkeypatch):
    monkeypatch.setenv("CONSENSUS_VALIDATOR_EXEC_TIMEOUT_SECONDS", "0.02")
    calls: list[str] = []

    async def exec_hung(_transaction):
        await asyncio.sleep(0.2)
        return _make_receipt("validator-1", Vote.AGREE)

    async def exec_vote(address: str, vote: Vote):
        return _make_receipt(address, vote)

    async def exec_replacement(_transaction):
        return _make_receipt("replacement", Vote.AGREE)

    def node_factory(validator, *_args):
        calls.append(validator["address"])
        if validator["address"] == "validator-1":
            return SimpleNamespace(exec_transaction=exec_hung)
        if validator["address"] == "replacement":
            return SimpleNamespace(exec_transaction=exec_replacement)
        vote = Vote.AGREE if validator["address"] == "validator-4" else Vote.DISAGREE
        return SimpleNamespace(
            exec_transaction=lambda _transaction, address=validator["address"]: (
                exec_vote(address, vote)
            )
        )

    context = _make_context(
        validators=["validator-1", "validator-2", "validator-3", "validator-4"],
        snapshot_addresses=[
            "leader",
            "validator-1",
            "validator-2",
            "validator-3",
            "validator-4",
            "replacement",
        ],
        node_factory=node_factory,
    )

    await CommittingState().handle(context)

    assert calls.count("validator-2") == 1
    assert calls.count("validator-3") == 1
    assert calls.count("validator-4") == 1
    assert "replacement" in calls
    assert [result.node_config["address"] for result in context.validation_results] == [
        "replacement",
        "validator-2",
        "validator-3",
        "validator-4",
    ]


@pytest.mark.asyncio
async def test_cancelling_the_transaction_stops_its_validators(monkeypatch):
    """A cancelled transaction must not leave validators writing to it."""
    monkeypatch.setenv("CONSENSUS_VALIDATOR_EXEC_TIMEOUT_SECONDS", "30")
    started = asyncio.Event()
    cancelled: list[str] = []
    finished: list[str] = []

    async def exec_long(_transaction, address: str):
        started.set()
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            cancelled.append(address)
            raise
        finished.append(address)
        return _make_receipt(address, Vote.AGREE)

    def node_factory(validator, *_args):
        return SimpleNamespace(
            exec_transaction=lambda transaction, address=validator[
                "address"
            ]: exec_long(transaction, address)
        )

    validators = ["validator-1", "validator-2", "validator-3"]
    context = _make_context(validators=validators, node_factory=node_factory)

    handle_task = asyncio.create_task(CommittingState().handle(context))
    await asyncio.wait_for(started.wait(), timeout=2)
    await asyncio.sleep(0.05)
    before = {task for task in asyncio.all_tasks() if not task.done()}

    handle_task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await handle_task

    assert sorted(cancelled) == validators
    assert finished == []
    current = asyncio.current_task()
    leftover = [task for task in before if not task.done() and task is not current]
    assert leftover == []
    writes_after_cancel = context.transactions_processor.add_state_timestamp.call_count
    await asyncio.sleep(0.05)
    assert (
        context.transactions_processor.add_state_timestamp.call_count
        == writes_after_cancel
    )


@pytest.mark.asyncio
async def test_cancellation_during_straggler_cleanup_is_not_swallowed(monkeypatch):
    """Cancelling while quorum stragglers unwind must still stop the transaction."""
    monkeypatch.setenv("CONSENSUS_VALIDATOR_EXEC_TIMEOUT_SECONDS", "30")
    unwinding = asyncio.Event()

    async def exec_fast(_transaction, address: str):
        return _make_receipt(address, Vote.AGREE)

    async def exec_slow_to_unwind(_transaction):
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            unwinding.set()
            # Keep the caller inside the straggler cleanup for a while.
            await asyncio.sleep(0.3)
            raise
        return _make_receipt("slow", Vote.DISAGREE)

    def node_factory(validator, *_args):
        if validator["address"] in {"validator-4", "validator-5"}:
            return SimpleNamespace(exec_transaction=exec_slow_to_unwind)
        return SimpleNamespace(
            exec_transaction=lambda transaction, address=validator[
                "address"
            ]: exec_fast(transaction, address)
        )

    context = _make_context(
        validators=[f"validator-{n}" for n in range(1, 6)],
        node_factory=node_factory,
    )

    handle_task = asyncio.create_task(CommittingState().handle(context))
    await asyncio.wait_for(unwinding.wait(), timeout=2)
    handle_task.cancel()

    # Before the fix the cleanup absorbed the cancellation and handle() went on
    # to return the next state.
    with pytest.raises(asyncio.CancelledError):
        await handle_task


def _slow_to_stop(stopped: list[str], stop_delay: float):
    """An execution that keeps running for `stop_delay` after being cancelled."""

    async def run(_transaction, address: str = "leader"):
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            pass
        # Shielded from further cancellation: models cleanup that cannot be
        # interrupted, such as a GenVM run that is slow to tear down.
        deadline = asyncio.get_running_loop().time() + stop_delay
        while asyncio.get_running_loop().time() < deadline:
            try:
                await asyncio.sleep(0.01)
            except asyncio.CancelledError:
                pass
        stopped.append(address)
        raise asyncio.CancelledError

    return run


@pytest.mark.asyncio
async def test_cancel_and_wait_outlasts_repeated_cancellation_of_the_caller():
    from backend.consensus.base import _cancel_and_wait

    stopped: list[str] = []
    child = asyncio.create_task(_slow_to_stop(stopped, 0.3)(None))
    await asyncio.sleep(0.01)

    async def caller():
        try:
            await asyncio.sleep(30)
        except asyncio.CancelledError:
            await _cancel_and_wait([child])
            raise

    caller_task = asyncio.create_task(caller())
    await asyncio.sleep(0.01)
    caller_task.cancel()
    for _ in range(5):
        await asyncio.sleep(0.03)
        assert not caller_task.done(), "caller finished while its child still ran"
        caller_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await caller_task
    assert stopped == ["leader"]
    assert child.done()


@pytest.mark.asyncio
async def test_transaction_does_not_finish_before_slow_validators_stop(monkeypatch):
    """The claim is released when the task ends, so it must outlive its children."""
    monkeypatch.setenv("CONSENSUS_VALIDATOR_EXEC_TIMEOUT_SECONDS", "30")
    stopped: list[str] = []
    slow = _slow_to_stop(stopped, 0.3)
    started = asyncio.Event()

    def node_factory(validator, *_args):
        async def exec_transaction(transaction, address=validator["address"]):
            started.set()
            return await slow(transaction, address)

        return SimpleNamespace(exec_transaction=exec_transaction)

    validators = ["validator-1", "validator-2", "validator-3"]
    context = _make_context(validators=validators, node_factory=node_factory)

    handle_task = asyncio.create_task(CommittingState().handle(context))
    await asyncio.wait_for(started.wait(), timeout=2)
    await asyncio.sleep(0.02)

    handle_task.cancel()
    # Shutdown re-cancels a task that has not stopped yet; that must not make
    # it finish (and release its claim) ahead of its validators.
    for _ in range(5):
        await asyncio.sleep(0.03)
        assert not handle_task.done(), "transaction finished before its validators"
        handle_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await handle_task
    assert sorted(stopped) == validators


@pytest.mark.asyncio
async def test_cancelled_straggler_cleanup_waits_for_stragglers(monkeypatch):
    monkeypatch.setenv("CONSENSUS_VALIDATOR_EXEC_TIMEOUT_SECONDS", "30")
    stopped: list[str] = []
    slow = _slow_to_stop(stopped, 0.3)
    slow_started = asyncio.Event()

    async def exec_fast(_transaction, address: str):
        await slow_started.wait()
        return _make_receipt(address, Vote.AGREE)

    def node_factory(validator, *_args):
        address = validator["address"]
        if address in {"validator-4", "validator-5"}:

            async def exec_slow(transaction, address=address):
                slow_started.set()
                return await slow(transaction, address)

            return SimpleNamespace(exec_transaction=exec_slow)
        return SimpleNamespace(
            exec_transaction=lambda transaction, address=address: exec_fast(
                transaction, address
            )
        )

    context = _make_context(
        validators=[f"validator-{n}" for n in range(1, 6)],
        node_factory=node_factory,
    )

    handle_task = asyncio.create_task(CommittingState().handle(context))
    await asyncio.wait_for(slow_started.wait(), timeout=2)
    # Quorum is reached by the three fast validators; the transaction is now
    # cancelling the two stragglers, which take 0.3s to stop.
    await asyncio.sleep(0.05)
    assert not handle_task.done()
    handle_task.cancel()
    await asyncio.sleep(0.05)
    assert not handle_task.done(), "transaction finished before its stragglers"

    with pytest.raises(asyncio.CancelledError):
        await handle_task
    assert sorted(stopped) == ["validator-4", "validator-5"]


@pytest.mark.asyncio
async def test_transaction_does_not_finish_before_slow_leader_stops(monkeypatch):
    """Cancelling during leader execution must stop the leader before the task ends."""
    from backend.consensus.base import ProposingState

    monkeypatch.setenv("CONSENSUS_LEADER_EXEC_TIMEOUT_SECONDS", "30")
    stopped: list[str] = []
    slow = _slow_to_stop(stopped, 0.3)
    started = asyncio.Event()

    def node_factory(_validator, *_args):
        async def exec_transaction(transaction):
            started.set()
            return await slow(transaction)

        return SimpleNamespace(exec_transaction=exec_transaction)

    context = _make_context(validators=["validator-1"], node_factory=node_factory)
    context.transaction.execution_mode = "NORMAL"
    context.involved_validators = [{"address": "leader"}, {"address": "validator-1"}]

    handle_task = asyncio.create_task(ProposingState().handle(context))
    await asyncio.wait_for(started.wait(), timeout=2)
    await asyncio.sleep(0.02)

    handle_task.cancel()
    for _ in range(5):
        await asyncio.sleep(0.03)
        assert not handle_task.done(), "transaction finished before its leader"
        handle_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await handle_task
    assert stopped == ["leader"]


@pytest.mark.asyncio
async def test_cancellation_during_validator_timeout_cleanup_is_not_swallowed(
    monkeypatch,
):
    """Cancelling while a timed-out validator is being stopped must propagate."""
    monkeypatch.setenv("CONSENSUS_VALIDATOR_EXEC_TIMEOUT_SECONDS", "0.05")
    stopped: list[str] = []
    cleaning_up = asyncio.Event()

    def node_factory(validator, *_args):
        async def exec_and_signal(transaction, address=validator["address"]):
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                # The slot timed out and the cleanup just cancelled us.
                cleaning_up.set()
                deadline = asyncio.get_running_loop().time() + 0.3
                while asyncio.get_running_loop().time() < deadline:
                    try:
                        await asyncio.sleep(0.01)
                    except asyncio.CancelledError:
                        pass
                stopped.append(address)
                raise

        return SimpleNamespace(exec_transaction=exec_and_signal)

    context = _make_context(validators=["validator-1"], node_factory=node_factory)

    handle_task = asyncio.create_task(CommittingState().handle(context))
    await asyncio.wait_for(cleaning_up.wait(), timeout=2)
    handle_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await handle_task
    assert stopped == ["validator-1"]


@pytest.mark.asyncio
async def test_cancellation_during_leader_timeout_cleanup_is_not_swallowed(
    monkeypatch,
):
    from backend.consensus.base import ProposingState

    monkeypatch.setenv("CONSENSUS_LEADER_EXEC_TIMEOUT_SECONDS", "0.05")
    stopped: list[str] = []
    cleaning_up = asyncio.Event()

    def node_factory(_validator, *_args):
        async def exec_transaction(_transaction):
            try:
                await asyncio.sleep(30)
            except asyncio.CancelledError:
                cleaning_up.set()
                deadline = asyncio.get_running_loop().time() + 0.3
                while asyncio.get_running_loop().time() < deadline:
                    try:
                        await asyncio.sleep(0.01)
                    except asyncio.CancelledError:
                        pass
                stopped.append("leader")
                raise

        return SimpleNamespace(exec_transaction=exec_transaction)

    context = _make_context(validators=["validator-1"], node_factory=node_factory)
    context.transaction.execution_mode = "NORMAL"
    context.involved_validators = [{"address": "leader"}, {"address": "validator-1"}]

    handle_task = asyncio.create_task(ProposingState().handle(context))
    await asyncio.wait_for(cleaning_up.wait(), timeout=2)
    handle_task.cancel()

    with pytest.raises(asyncio.CancelledError):
        await handle_task
    assert stopped == ["leader"]


@pytest.mark.asyncio
async def test_slot_timeout_waits_for_the_overrun_execution_to_stop(monkeypatch):
    """A timed-out validator is stopped before the transaction moves on."""
    monkeypatch.setenv("CONSENSUS_VALIDATOR_EXEC_TIMEOUT_SECONDS", "0.05")
    stopped: list[str] = []
    slow = _slow_to_stop(stopped, 0.3)

    def node_factory(validator, *_args):
        return SimpleNamespace(
            exec_transaction=lambda transaction, address=validator["address"]: slow(
                transaction, address
            )
        )

    context = _make_context(validators=["validator-1"], node_factory=node_factory)

    await CommittingState().handle(context)

    assert stopped == ["validator-1"]
    assert context.validation_results[0].vote == Vote.TIMEOUT
