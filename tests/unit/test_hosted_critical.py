import asyncio
import json
from copy import deepcopy
from unittest.mock import AsyncMock, Mock

import pytest

from backend.domain.types import LLMProvider, Validator
from backend.node.create_nodes.providers import (
    get_default_provider_for,
    validate_hosted_binding,
)
from backend.protocol_rpc import endpoints
from backend.protocol_rpc.exceptions import InvalidParams, JSONRPCError
from backend.validators import Manager, NoActiveValidator


@pytest.fixture
def hosted(monkeypatch):
    monkeypatch.delenv("VALIDATORS_CONFIG_JSON", raising=False)
    monkeypatch.setenv("VITE_IS_HOSTED", "true")
    monkeypatch.setenv("ADMIN_API_KEY", "test-admin")


def _provider(**overrides) -> LLMProvider:
    spec = get_default_provider_for("openai", "gpt-4o")
    fields = {
        "provider": spec.provider,
        "model": spec.model,
        "config": dict(spec.config),
        "plugin": spec.plugin,
        "plugin_config": dict(spec.plugin_config),
    }
    fields.update(overrides)
    return LLMProvider(**fields)


async def _manager(*addresses: str) -> tuple[Manager, Mock]:
    genvm = Mock(start_module=AsyncMock(), stop_module=AsyncMock(), llm_config_base={})
    manager = Manager(Mock(), genvm)
    manager.registry.get_all_validators = Mock(
        return_value=[Validator(a, 1, _provider()).to_dict() for a in addresses]
    )
    await manager.restart()
    return manager, genvm


def test_registered_binding_is_accepted(hosted):
    validate_hosted_binding(_provider())


@pytest.mark.parametrize(
    "overrides",
    [
        {"plugin": "custom"},
        {
            "plugin_config": {
                "api_url": "https://example.test",
                "api_key_env_var": "OPENAIKEY",
            }
        },
        {
            "plugin_config": {
                "api_url": "https://api.openai.com",
                "api_key_env_var": "DBPASSWORD",
            }
        },
        {
            "plugin_config": {
                "api_url": "https://api.openai.com",
                "api_key_env_var": "${ENV[X]}",
            }
        },
        {"config": {"note": "${ENV[DBPASSWORD]}"}},
    ],
)
def test_other_bindings_are_rejected(hosted, overrides):
    with pytest.raises(ValueError):
        validate_hosted_binding(_provider(**overrides))
    with pytest.raises(InvalidParams):
        endpoints._require_hosted_binding(_provider(**overrides))


def test_deployment_configuration_extends_the_bindings(hosted, monkeypatch):
    routed = _provider(
        provider="llm-router",
        plugin="openai-compatible",
        plugin_config={
            "api_url": "https://router.example.test",
            "api_key_env_var": "LLM_ROUTER_API_KEY",
        },
    )
    with pytest.raises(ValueError):
        validate_hosted_binding(routed)
    monkeypatch.setenv(
        "VALIDATORS_CONFIG_JSON",
        json.dumps(
            [
                {
                    "provider": "llm-router",
                    "model": "any",
                    "plugin": "openai-compatible",
                    "plugin_config": routed.plugin_config,
                },
                {"provider": "openrouter", "model": "any"},
            ]
        ),
    )
    validate_hosted_binding(routed)


def test_local_studio_accepts_any_binding(monkeypatch):
    monkeypatch.delenv("VITE_IS_HOSTED", raising=False)
    monkeypatch.delenv("ADMIN_API_KEY", raising=False)
    validate_hosted_binding(_provider(plugin="custom"))


@pytest.mark.asyncio
async def test_hosted_simulations_do_not_restart_the_llm_module(hosted):
    manager, genvm = await _manager("0xa")

    async def simulate(marker):
        spec = _provider()
        spec.plugin_config["mock_response"] = {"response": marker}
        async with manager.temporal_snapshot([Validator("0xb", 1, spec)]) as snap:
            await asyncio.sleep(0)
            data = snap.nodes[0].genvm_host_data
            assert data["studio_llm_id"] == "node-0xa"
            assert data["mock_response"]["response"] == marker

    await asyncio.gather(simulate("one"), simulate("two"))
    async with manager.snapshot() as snap:
        assert "mock_response" not in snap.nodes[0].genvm_host_data
    genvm.start_module.assert_awaited_once()
    genvm.stop_module.assert_awaited_once()


@pytest.mark.asyncio
async def test_hosted_simulation_maps_validators_to_distinct_nodes(hosted):
    manager, _ = await _manager("0xa", "0xb")
    requested = [Validator(a, 1, _provider()) for a in ("0x1", "0x2")]
    async with manager.temporal_snapshot(requested) as snap:
        assert {n.validator.address for n in snap.nodes} == {"0xa", "0xb"}

    requested.append(Validator("0x3", 1, _provider()))
    with pytest.raises(NoActiveValidator):
        async with manager.temporal_snapshot(requested):
            pass
    async with manager.temporal_snapshot(requested, fallback_to_pool=True) as snap:
        assert len(snap.nodes) == 2


@pytest.mark.asyncio
async def test_hosted_never_resolves_a_credential_into_host_data(hosted, monkeypatch):
    monkeypatch.setenv("OPENAIKEY", "test-provider-secret")
    manager = Manager(Mock(), Mock())
    snap = await manager._get_snap_from_validators(
        [Validator("0xa", 1, _provider(plugin="custom"))]
    )
    assert "test-provider-secret" not in repr(snap)
    assert "custom_plugin_data" not in snap.nodes[0].genvm_host_data


@pytest.mark.asyncio
async def test_hosted_simulation_keeps_fallbacks_inside_the_selection(hosted):
    genvm = Mock(start_module=AsyncMock(), stop_module=AsyncMock(), llm_config_base={})
    manager = Manager(Mock(), genvm)
    other = get_default_provider_for("anthropic", "claude-sonnet-4-5")
    manager.registry.get_all_validators = Mock(
        return_value=[
            Validator("0xa", 1, _provider()).to_dict(),
            Validator("0xb", 1, other).to_dict(),
        ]
    )
    await manager.restart()
    async with manager.snapshot() as active:
        assert active.nodes[0].genvm_host_data["fallback_llm_id"] == "node-0xb"

    async with manager.temporal_snapshot([Validator("0x1", 1, _provider())]) as snap:
        assert "fallback_llm_id" not in snap.nodes[0].genvm_host_data
        assert snap.nodes[0].validator.fallback_validator is None

    both = [Validator("0x1", 1, _provider()), Validator("0x2", 1, deepcopy(other))]
    async with manager.temporal_snapshot(both) as snap:
        links = {
            n.validator.address: n.genvm_host_data["fallback_llm_id"]
            for n in snap.nodes
        }
        assert links == {"0xa": "node-0xb", "0xb": "node-0xa"}
    async with manager.snapshot() as active:
        assert active.nodes[0].genvm_host_data["fallback_llm_id"] == "node-0xb"


_MOCK = {"mock_response": {"response": {"hi": "{}"}}}


def _sim_config(**plugin_config) -> dict:
    return {
        "validators": [
            {
                "stake": 1,
                "provider": "openai",
                "model": "gpt-4o",
                "config": {},
                "plugin": "openai-compatible",
                "plugin_config": plugin_config,
            }
        ]
    }


def _send(sim_config, parser):
    return endpoints.send_raw_transaction(
        Mock(), Mock(), parser, Mock(), "0xdead", sim_config
    )


class _Admitted(Exception):
    pass


@pytest.fixture
def parser():
    return Mock(decode_signed_transaction=Mock(side_effect=_Admitted))


@pytest.mark.parametrize("env", ["VITE_IS_HOSTED", "ADMIN_API_KEY"])
@pytest.mark.parametrize(
    "sim_config",
    [
        _sim_config(**_MOCK),
        _sim_config(mock_web_response={"nondet_web_render": {"https://x": {}}}),
        _sim_config(),
        {"validators": [{"provider": "openai", "model": "gpt-4o"}]},
        {**_sim_config(), "genvm_datetime": "2026-01-01T00:00:00Z"},
    ],
)
def test_hosted_transactions_reject_caller_validators(
    monkeypatch, parser, env, sim_config
):
    monkeypatch.delenv("VITE_IS_HOSTED", raising=False)
    monkeypatch.delenv("ADMIN_API_KEY", raising=False)
    monkeypatch.setenv(env, "true")
    with pytest.raises(JSONRPCError, match="not allowed in transactions") as exc:
        _send(sim_config, parser)
    assert exc.value.code == -32602
    parser.decode_signed_transaction.assert_not_called()


@pytest.mark.parametrize(
    "sim_config",
    [
        None,
        {},
        {"validators": []},
        {"validators": None, "genvm_datetime": None},
        {"validators": [], "genvm_datetime": None, "genvm_executor_selector": None},
    ],
)
def test_hosted_transactions_with_unset_sim_config_proceed(hosted, parser, sim_config):
    with pytest.raises(_Admitted):
        _send(sim_config, parser)


def test_local_transactions_accept_mocked_validators(monkeypatch, parser):
    monkeypatch.delenv("VITE_IS_HOSTED", raising=False)
    monkeypatch.delenv("ADMIN_API_KEY", raising=False)
    plugin_config = {**_provider().plugin_config, **_MOCK}
    with pytest.raises(_Admitted):
        _send(_sim_config(**plugin_config), parser)


@pytest.mark.asyncio
async def test_hosted_simulations_accept_mocked_validators(hosted, monkeypatch):
    manager, _ = await _manager("0xa")
    seen = {}

    async def run(*args, **kwargs):
        seen["called"] = True
        raise _Admitted

    monkeypatch.setattr(endpoints, "_gen_call_with_validator", run)
    accounts = Mock()
    accounts.create_new_account.return_value = Mock(address="0xb", key="0x1")
    with pytest.raises(_Admitted):
        await endpoints._execute_call_with_snapshot(
            Mock(),
            accounts,
            Mock(),
            Mock(),
            manager,
            Mock(),
            {"sim_config": _sim_config(**_MOCK)},
        )
    assert seen["called"]
