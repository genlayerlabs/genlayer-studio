import asyncio
import json
from unittest.mock import AsyncMock, Mock

import pytest

from backend.domain.types import Validator
from backend.node.base import _genvm_environment
from backend.node.create_nodes.providers import (
    get_default_provider_for,
    validate_provider,
    validate_hosted_binding,
    provider_for_sim_validator,
)
from backend.protocol_rpc import endpoints
from backend.protocol_rpc.api_key_redaction import scrub_sentry_event
from backend.protocol_rpc.broadcast import Broadcast
from backend.protocol_rpc.exceptions import InvalidParams, JSONRPCError
from backend.protocol_rpc.rate_limiter import CALLER_ID
from backend.protocol_rpc.redaction import sanitize_rpc_private_keys
from backend.protocol_rpc.websocket import _public_event, websocket_handler
from backend.validators import Manager


@pytest.fixture(autouse=True)
def hosted(monkeypatch):
    monkeypatch.delenv("VALIDATORS_CONFIG_JSON", raising=False)
    monkeypatch.setenv("VITE_IS_HOSTED", "true")
    monkeypatch.setenv("ADMIN_API_KEY", "test-admin")


@pytest.mark.parametrize(
    "method",
    [
        "add_provider",
        "update_provider",
        "create_validator",
        "replace_validators",
        "update_validator",
        "create_random_validator",
        "create_random_validators",
    ],
)
def test_provider_configuration_is_deployment_managed(method):
    with pytest.raises(JSONRPCError, match="not available"):
        getattr(endpoints, method)(admin_key="test-admin")


def test_validate_and_copy_preserve_registered_defaults():
    p = get_default_provider_for("openai", "gpt-4o")
    validate_provider(p)
    assert p.id is None
    p.plugin_config.clear()
    assert get_default_provider_for("openai", "gpt-4o").plugin_config


def test_reject_stored_credential_mismatch():
    p = get_default_provider_for("openai", "gpt-4o")
    validate_hosted_binding(p)
    p.plugin_config["api_key_env_var"] = "UNRELATED_SETTING"
    with pytest.raises(ValueError):
        validate_hosted_binding(p)


def test_manager_does_not_inherit_application_secrets(monkeypatch):
    monkeypatch.setenv("DBPASSWORD", "test-db")
    monkeypatch.setenv("LLM_ROUTER_API_KEY", "test-provider")
    env = _genvm_environment()
    assert env["LLM_ROUTER_API_KEY"] == "test-provider"
    assert not {"ADMIN_API_KEY", "DBPASSWORD", "REDIS_URL", "SENTRY_DSN"} & env.keys()


@pytest.mark.asyncio
async def test_local_custom_plugin_does_not_copy_key_into_host_data(monkeypatch):
    monkeypatch.delenv("VITE_IS_HOSTED")
    monkeypatch.delenv("ADMIN_API_KEY")
    monkeypatch.setenv("OPENAIKEY", "test-local-secret")
    spec = get_default_provider_for("openai", "gpt-4o")
    spec.plugin = "custom"
    manager = Manager(Mock(), Mock())
    snap = await manager._get_snap_from_validators([Validator("0xa", 1, spec)])
    assert "test-local-secret" not in repr(snap)
    assert "api_key_env_var" not in repr(snap.nodes[0].genvm_host_data)


@pytest.mark.asyncio
async def test_concurrent_simulations_use_only_active_backends():
    genvm = Mock(start_module=AsyncMock(), stop_module=AsyncMock(), llm_config_base={})
    manager = Manager(Mock(), genvm)
    preset = get_default_provider_for("openai", "gpt-4o")
    manager.registry.get_all_validators = Mock(
        return_value=[Validator("0xa", 1, preset).to_dict()]
    )
    await manager.restart()

    async def select(marker):
        p = get_default_provider_for("openai", "gpt-4o")
        p.plugin_config["mock_response"] = {"response": marker}
        async with manager.temporal_snapshot([Validator("0xb", 1, p)]) as snap:
            await asyncio.sleep(0)
            data = snap.nodes[0].genvm_host_data
            assert data["studio_llm_id"] == "node-0xa"
            assert data["mock_response"]["response"] == marker

    marker = "${ENV[UNRESOLVED_TEST_NAME]}"
    await asyncio.gather(select(marker), select("two"))
    assert marker not in repr(genvm.start_module.await_args)
    async with manager.snapshot() as snap:
        assert "mock_response" not in snap.nodes[0].genvm_host_data
    genvm.start_module.assert_awaited_once()
    genvm.stop_module.assert_awaited_once()


def test_simulation_limits_and_transaction_pool():
    spec = {"provider": "openai", "model": "gpt-4o"}
    endpoints._validate_sim_config_validators({"validators": [spec]})
    with pytest.raises(InvalidParams):
        endpoints._validate_sim_config_validators(
            {"validators": [spec]}, transaction=True
        )
    with pytest.raises(InvalidParams):
        endpoints._validate_sim_config_validators({"validators": [spec] * 9})
    for options in [{"max_tokens": 0}, {"temperature": 3}, {"unlisted": True}]:
        with pytest.raises(JSONRPCError):
            endpoints._validate_sim_config_validators(
                {"validators": [dict(spec, config=options)]}
            )


@pytest.mark.asyncio
async def test_hosted_inventory_does_not_probe():
    registry = Mock(
        get_all_dict=AsyncMock(
            return_value=[{"id": 1, "provider": "openai", "model": "gpt-4o"}]
        )
    )
    manager = Mock()
    result = await endpoints.get_providers_and_models(registry, manager)
    manager.try_llms.assert_not_called()
    assert result[0]["plugin_config"] == {}


def test_historical_receipt_sanitized_even_in_debug(monkeypatch):
    monkeypatch.setenv("SHOW_VALIDATOR_PRIVATE_KEYS_IN_RPC", "true")
    receipt = {
        "raw_error": {
            "ctx": {"host_data": {"custom_plugin_data": "secret"}, "status": 503}
        },
        "private_key": "secret",
    }
    assert sanitize_rpc_private_keys([receipt]) == [
        {"raw_error": {"ctx": {"status": 503}}}
    ]
    assert "host_data" in receipt["raw_error"]["ctx"]


def test_sentry_removes_request_and_credentials():
    event = {
        "request": {
            "url": "https://example.test/?secret",
            "data": "secret",
            "headers": {"X-API-Key": "secret"},
        },
        "user": {"id": "secret"},
        "extra": {"admin_key": "secret", "vars": {"password": "secret"}},
    }
    assert "secret" not in repr(scrub_sentry_event(event))


@pytest.mark.asyncio
async def test_public_websocket_filters_and_rejects_foreign_origin():
    ws = Mock(
        headers={"origin": "https://other.example", "host": "studio.example"},
        close=AsyncMock(),
    )
    await websocket_handler(ws, Broadcast())
    ws.close.assert_awaited_once_with(code=1008)
    for name in [
        "endpoint_call",
        "endpoint_success",
        "endpoint_error",
        "contract_stdout",
    ]:
        assert (
            _public_event(
                json.dumps({"event": name, "data": {"data": {"params": "secret"}}})
            )
            is None
        )
    msg = _public_event(
        json.dumps(
            {
                "event": "transaction_status_updated",
                "data": {"data": {"hash": "0xaa", "traceback": "secret"}},
            }
        )
    )
    assert "secret" not in msg and "0xaa" in msg


@pytest.mark.asyncio
async def test_slow_websocket_is_bounded():
    broadcast = Broadcast()
    async with broadcast.subscribe("test") as sub:
        for i in range(40):
            await broadcast.publish(channel="test", message=str(i))
        assert (await anext(sub)).message == "8"


@pytest.mark.asyncio
async def test_admission_is_per_identity(monkeypatch):
    monkeypatch.setattr(endpoints, "_PER_CALLER_CONCURRENCY", 1)
    token = CALLER_ID.set("test-a")
    try:
        async with endpoints._admit_genvm_call("gen_call", "0xa"):
            with pytest.raises(JSONRPCError):
                async with endpoints._admit_genvm_call("gen_call", "0xb"):
                    pytest.fail("second slot admitted")
            other = CALLER_ID.set("test-b")
            try:
                async with endpoints._admit_genvm_call("gen_call", "0xa"):
                    pass
            finally:
                CALLER_ID.reset(other)
    finally:
        CALLER_ID.reset(token)
    assert endpoints._active_executions == {}


def test_signature_separation(monkeypatch):
    monkeypatch.setattr(endpoints, "get_simulator_chain_id", lambda: 61999)
    monkeypatch.setenv("STUDIO_SIGNING_DOMAIN", "studio.example")
    prefix = endpoints._signature_prefix("upgrade")
    assert prefix == b"GenLayer Studio v1:61999:studio.example:upgrade:"
    assert endpoints._signature_prefix("cancel") != prefix
    monkeypatch.setenv("STUDIO_SIGNING_DOMAIN", "second.example")
    assert endpoints._signature_prefix("upgrade") != prefix


def test_deployment_catalog_limits_models(monkeypatch):
    monkeypatch.setenv(
        "VALIDATORS_CONFIG_JSON",
        json.dumps([{"provider": "openai", "model": "studio-only"}]),
    )
    spec = provider_for_sim_validator("openai", "studio-only", None, None, None)
    assert spec.model == "studio-only"
    with pytest.raises(ValueError, match="not registered"):
        provider_for_sim_validator("openai", "gpt-4o", None, None, None)


def test_admin_throttle_is_bounded_by_identity_and_time(monkeypatch):
    monkeypatch.setattr(endpoints, "_admin_failures", endpoints.OrderedDict())
    clock = Mock(monotonic=Mock(return_value=10))
    monkeypatch.setattr(endpoints, "time", clock)
    token = CALLER_ID.set("test-a")
    try:
        for _ in range(5):
            assert not endpoints._admin_key_matches("wrong", "test-admin")
        assert not endpoints._admin_key_matches("test-admin", "test-admin")
        CALLER_ID.set("test-b")
        assert endpoints._admin_key_matches("test-admin", "test-admin")
        CALLER_ID.set("test-a")
        clock.monotonic.return_value = 71
        assert endpoints._admin_key_matches("test-admin", "test-admin")
    finally:
        CALLER_ID.reset(token)


def test_worker_does_not_expose_shutdown():
    from backend.consensus.worker_service import app

    assert "/stop" not in {getattr(route, "path", None) for route in app.routes}


@pytest.mark.asyncio
async def test_ambiguous_api_key_prefix_is_never_deactivated():
    from backend.protocol_rpc.api_key_usage import _select_api_keys

    keys = [Mock(is_active=True), Mock(is_active=True)]
    session = Mock()
    query = session.query.return_value
    query.filter_by.return_value.limit.return_value.all.return_value = keys
    query.filter.return_value.order_by.return_value.all.return_value = keys
    with pytest.raises(InvalidParams, match="Ambiguous"):
        await endpoints.admin_deactivate_api_key(
            session, "glk_aaaa", admin_key="test-admin"
        )
    with pytest.raises(InvalidParams, match="Ambiguous"):
        _select_api_keys(session, None, "glk_aaaa")
    session.flush.assert_not_called()
    assert all(k.is_active for k in keys)


def test_hosted_rejects_unsigned_chain_id():
    parser = Mock()
    parser.decode_signed_transaction.return_value.chain_id = None
    with pytest.raises(endpoints.InvalidTransactionError, match="InvalidChainId"):
        endpoints.send_raw_transaction(Mock(), Mock(), parser, Mock(), "fixture")


@pytest.mark.parametrize("redis_present", [False, True])
def test_metered_storage_is_unavailable_without_redis(monkeypatch, redis_present):
    from backend.protocol_rpc import contract_storage_quota as quota
    from backend.protocol_rpc.exceptions import ServerError

    monkeypatch.setattr(quota, "daily_byte_limit", lambda: 5000)
    monkeypatch.setattr(quota, "effective_daily_byte_limit", lambda *_: (5000, False))
    monkeypatch.setattr(quota, "live_state_column_size", lambda *_: 100)
    client = Mock()
    client.eval.side_effect = ConnectionError("fixture")
    monkeypatch.setattr(quota, "_get_redis", lambda: client if redis_present else None)
    with pytest.raises(ServerError, match="temporarily unavailable"):
        quota.enforce_contract_storage_quota(Mock(), "0x" + "a" * 40, "fixture")


def test_public_catalog_has_no_backend_configuration():
    from backend.protocol_rpc.explorer.queries import (
        _serialize_provider,
        _serialize_validator,
    )

    row = Mock(config={"internal": 1}, plugin_config={"internal": 1})
    for serialize in (_serialize_provider, _serialize_validator):
        result = serialize(row)
        assert result["config"] == result["plugin_config"] == {}
    registry = Mock()
    registry.get_all_validators.return_value = [
        {"config": {"internal": 1}, "plugin_config": {"internal": 1}}
    ]
    assert endpoints.get_all_validators(registry) == [
        {"config": {}, "plugin_config": {}}
    ]


def test_private_diagnostics_and_priced_methods():
    from backend.protocol_rpc.rate_limit_methods import classify_rpc_body

    with pytest.raises(JSONRPCError, match="not available"):
        endpoints.dev_get_pool_status(Mock())
    calls = [
        {"method": name}
        for name in ("ping", "gen_getContractSchemaForCode", "sim_lintContract")
    ]
    assert classify_rpc_body(json.dumps(calls).encode()) == (False, 7)
    with pytest.raises(InvalidParams, match="size limit"):
        endpoints.sim_lint_contract("a" * (512 * 1024 + 1))


def test_upgrade_nonce_ignores_ordinary_calls_with_domain(monkeypatch):
    monkeypatch.setenv("STUDIO_SIGNING_DOMAIN", "test.example")
    session = Mock()
    by_address = session.query.return_value.filter.return_value
    by_address.count.return_value = 42
    by_address.filter.return_value.count.return_value = 2
    assert endpoints.get_contract_nonce(session, "0x" + "a" * 40) == 2
    monkeypatch.delenv("STUDIO_SIGNING_DOMAIN")
    assert endpoints.get_contract_nonce(session, "0x" + "a" * 40) == 42


def test_upgrade_rejects_invalid_admin_before_contract_access():
    session = Mock()
    with pytest.raises(JSONRPCError, match="authorization required"):
        endpoints.admin_upgrade_contract_code(
            session, "0x" + "a" * 40, "fixture", admin_key="wrong"
        )
    session.query.assert_not_called()
