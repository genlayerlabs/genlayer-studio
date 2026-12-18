import pytest

from backend.node.base import _genvm_environment
from backend.protocol_rpc import endpoints
from backend.protocol_rpc.api_key_redaction import scrub_sentry_event
from backend.protocol_rpc.exceptions import InvalidParams
from backend.protocol_rpc.redaction import sanitize_rpc_private_keys


@pytest.fixture
def hosted(monkeypatch):
    monkeypatch.setenv("VITE_IS_HOSTED", "true")
    monkeypatch.setenv("ADMIN_API_KEY", "test-admin")


def test_genvm_does_not_inherit_application_secrets(hosted, monkeypatch):
    monkeypatch.setenv("DBPASSWORD", "test-db")
    monkeypatch.setenv("REDIS_URL", "redis://test")
    monkeypatch.setenv("SENTRY_DSN", "https://test")
    monkeypatch.setenv("LLM_ROUTER_API_KEY", "test-provider")
    monkeypatch.setenv("UNHARDCODED_API_KEY", "test-unhardcoded")
    env = _genvm_environment()
    assert env["LLM_ROUTER_API_KEY"] == "test-provider"
    assert env["UNHARDCODED_API_KEY"] == "test-unhardcoded"
    assert not {"ADMIN_API_KEY", "DBPASSWORD", "REDIS_URL", "SENTRY_DSN"} & env.keys()


def test_genvm_environment_passthrough(hosted, monkeypatch):
    monkeypatch.setenv("MY_PROVIDER_KEY", "test-extra")
    assert "MY_PROVIDER_KEY" not in _genvm_environment()
    monkeypatch.setenv("GENVM_ENV_PASSTHROUGH", "MY_PROVIDER_KEY, OTHER")
    assert _genvm_environment()["MY_PROVIDER_KEY"] == "test-extra"


def test_local_genvm_inherits_the_environment(monkeypatch):
    monkeypatch.delenv("VITE_IS_HOSTED", raising=False)
    monkeypatch.delenv("ADMIN_API_KEY", raising=False)
    assert _genvm_environment() is None


def test_receipts_never_carry_host_data(monkeypatch):
    monkeypatch.setenv("SHOW_VALIDATOR_PRIVATE_KEYS_IN_RPC", "true")
    receipt = {
        "raw_error": {
            "ctx": {"host_data": {"custom_plugin_data": "secret"}, "status": 503}
        },
        "private_key": "kept-locally",
    }
    assert sanitize_rpc_private_keys([receipt]) == [
        {"raw_error": {"ctx": {"status": 503}}, "private_key": "kept-locally"}
    ]
    assert "host_data" in receipt["raw_error"]["ctx"]


def test_hosted_never_shows_private_keys(hosted, monkeypatch):
    monkeypatch.setenv("SHOW_VALIDATOR_PRIVATE_KEYS_IN_RPC", "true")
    assert sanitize_rpc_private_keys({"private_key": "secret", "a": 1}) == {"a": 1}


def test_sentry_redacts_credential_fields():
    event = {
        "request": {"headers": {"X-API-Key": "secret", "Authorization": "secret"}},
        "extra": {
            "admin_key": "secret",
            "nested": [{"password": "secret", "host_data": {"k": "secret"}}],
            "method": "sim_call",
        },
    }
    scrubbed = scrub_sentry_event(event)
    assert "secret" not in repr(scrubbed)
    assert scrubbed["extra"]["method"] == "sim_call"


@pytest.mark.parametrize(
    "candidate, expected",
    [
        ("test-admin", True),
        ("test-admiN", False),
        ("", False),
        (None, False),
        (1, False),
    ],
)
def test_admin_key_comparison(candidate, expected):
    assert endpoints._admin_key_matches(candidate, "test-admin") is expected


def test_hosted_lint_rejects_oversized_source(hosted):
    with pytest.raises(InvalidParams):
        endpoints.sim_lint_contract("#" * (512 * 1024 + 1))


@pytest.mark.asyncio
async def test_hosted_health_reports_only_status(hosted, monkeypatch):
    import json

    from backend.protocol_rpc import health

    monkeypatch.setattr(health._health_cache, "genvm_healthy", True)
    monkeypatch.setattr(health, "_genvm_consecutive_failures", 0)
    response = await health.health_check()
    assert response.status_code == 200
    assert set(json.loads(response.body)) == {"status", "timestamp"}

    monkeypatch.setattr(health._health_cache, "genvm_healthy", False)
    response = await health.health_check()
    assert response.status_code == 503
    assert set(json.loads(response.body)) == {"status", "timestamp"}
