from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from backend.consensus import base as consensus_base
from backend.consensus.worker import ConsensusWorker
from backend.database_handler.models import TransactionStatus
from backend.domain.types import SimConfig, Transaction, TransactionType
from backend.node.base import Node
from backend.protocol_rpc import endpoints
from backend.protocol_rpc.exceptions import JSONRPCError

CREATED_AT = "2026-01-01T00:00:00+00:00"
OVERRIDE = "2030-01-01T00:00:00Z"
ADDRESS = "0x" + "12" * 20


@pytest.fixture(params=["VITE_IS_HOSTED", "ADMIN_API_KEY"])
def hosted(request, monkeypatch):
    monkeypatch.delenv("VITE_IS_HOSTED", raising=False)
    monkeypatch.delenv("ADMIN_API_KEY", raising=False)
    monkeypatch.setenv(request.param, "true")


@pytest.fixture
def local(monkeypatch):
    monkeypatch.delenv("VITE_IS_HOSTED", raising=False)
    monkeypatch.delenv("ADMIN_API_KEY", raising=False)


class _Admitted(Exception):
    pass


def _send(sim_config):
    session = Mock()
    parser = Mock(decode_signed_transaction=Mock(side_effect=_Admitted))
    try:
        endpoints.send_raw_transaction(
            session, Mock(), parser, Mock(), "0xdead", sim_config
        )
    finally:
        session.add.assert_not_called()
        session.commit.assert_not_called()


@pytest.mark.parametrize(
    "sim_config, key",
    [
        ({"genvm_datetime": "2020-01-01T00:00:00Z"}, "genvm_datetime"),
        ({"genvm_datetime": OVERRIDE}, "genvm_datetime"),
        ({"genvm_datetime": "not a date"}, "genvm_datetime"),
        ({"genvm_datetime": ""}, "genvm_datetime"),
        ({"genvm_datetime": 0}, "genvm_datetime"),
        ({"validators": [], "genvm_datetime": OVERRIDE}, "genvm_datetime"),
        ({"validators": {}}, "validators"),
        (
            {"genvm_executor_selector_inferred": True},
            "genvm_executor_selector_inferred",
        ),
        ({"anything_new": 1}, "anything_new"),
    ],
)
def test_hosted_transactions_reject_caller_overrides(hosted, sim_config, key):
    with pytest.raises(JSONRPCError, match=f"sim_config.{key} is not allowed") as exc:
        _send(sim_config)
    assert exc.value.code == -32602


def test_hosted_executor_selector_keeps_its_own_checks(hosted, monkeypatch):
    sim_config = {"genvm_executor_selector": "v0.2.17"}
    monkeypatch.setattr(endpoints, "_genvm_debug_mode", lambda: "disabled")
    with pytest.raises(JSONRPCError, match="requires genvm debug mode"):
        _send(sim_config)
    monkeypatch.setattr(endpoints, "_genvm_debug_mode", lambda: "safe")
    with pytest.raises(_Admitted):
        _send(sim_config)


def test_local_transactions_accept_the_datetime(local):
    with pytest.raises(_Admitted):
        _send({"genvm_datetime": OVERRIDE})


def _transaction(sim_config, type=TransactionType.RUN_CONTRACT):
    return Transaction(
        hash="0xabc",
        status=TransactionStatus.PENDING,
        type=type,
        from_address="0x" + "34" * 20,
        to_address=ADDRESS,
        data={"calldata": "", "contract_code": ""},
        value=0,
        created_at=CREATED_AT,
        sim_config=SimConfig.from_dict(sim_config),
    )


async def _executed_at(type):
    node = MagicMock(run_contract=AsyncMock(), deploy_contract=AsyncMock())
    await Node.exec_transaction(node, _transaction({"genvm_datetime": OVERRIDE}, type))
    if type == TransactionType.DEPLOY_CONTRACT:
        return node.deploy_contract.await_args.args[4]
    return node.run_contract.await_args.args[3]


TYPES = [TransactionType.RUN_CONTRACT, TransactionType.DEPLOY_CONTRACT]


@pytest.mark.asyncio
@pytest.mark.parametrize("type", TYPES)
async def test_hosted_stored_datetime_does_not_reach_execution(hosted, type):
    assert await _executed_at(type) == CREATED_AT


@pytest.mark.asyncio
@pytest.mark.parametrize("type", TYPES)
async def test_local_stored_datetime_reaches_execution(local, type):
    assert await _executed_at(type) == OVERRIDE


def _child_sim_config(sim_config):
    context = SimpleNamespace(transaction=_transaction(sim_config))
    call = [ADDRESS, {"calldata": b""}, TransactionType.RUN_CONTRACT.value]
    return consensus_base._child_sim_config(context, call)


VALIDATORS = [{"provider": "openai", "model": "gpt-4o"}]


def test_hosted_children_do_not_inherit_overrides(hosted):
    overrides = {"validators": VALIDATORS, "genvm_datetime": OVERRIDE}
    assert _child_sim_config(overrides) is None
    child = _child_sim_config({**overrides, "genvm_executor_selector": "v0.2.17"})
    assert child == {
        "validators": [],
        "genvm_datetime": None,
        "genvm_executor_selector": "v0.2.17",
    }


def test_local_children_inherit_the_datetime(local):
    assert _child_sim_config({"genvm_datetime": OVERRIDE})["genvm_datetime"] == OVERRIDE


@pytest.mark.asyncio
async def test_hosted_stored_validators_do_not_replace_the_pool(hosted):
    manager = MagicMock()
    worker = ConsensusWorker(
        get_session=MagicMock(),
        msg_handler=MagicMock(),
        consensus_service=MagicMock(),
        validators_manager=manager,
        genvm_manager=MagicMock(),
        worker_id="test-worker",
    )
    worker.consensus_algorithm = MagicMock(exec_transaction=AsyncMock())
    row = _transaction({"validators": VALIDATORS}).to_dict()
    await worker.process_transaction(row, MagicMock())
    manager.temporal_snapshot.assert_not_called()
    manager.snapshot.assert_called_once()
    worker.consensus_algorithm.exec_transaction.assert_awaited_once()
