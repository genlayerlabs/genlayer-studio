import pytest
from backend.domain.types import LLMProvider
from backend.node.create_nodes.providers import (
    get_default_providers,
    provider_for_sim_validator,
    validate_provider,
)


def test_default_providers_valid():
    providers = get_default_providers()

    assert len(providers) > 0


@pytest.mark.parametrize(
    "llm_provider",
    [
        pytest.param(
            LLMProvider(
                plugin="openai-compatible",
                provider="custom provider",
                model="custom model",
                config={},
                plugin_config={
                    "api_key_env_var": "some api key",
                    "api_url": None,
                },
            ),
            id="custom openai",
        ),
        pytest.param(
            LLMProvider(
                plugin="openai-compatible",
                provider="heuristai",
                model="mistralai/mixtral-8x7b-instruct",
                config={
                    "max_tokens": 100,
                    "temperature": 0.5,
                },
                plugin_config={
                    "api_key_env_var": "some api key",
                    "api_url": "https://llm-gateway.heurist.xyz",
                },
            ),
            id="heuristai",
        ),
        pytest.param(
            LLMProvider(
                plugin="ollama",
                provider="custom provider",
                model="custom model",
                config={
                    "mirostat": 0,
                    "mirostat_eta": 0.1,
                    "microstat_tau": 5,
                    "num_ctx": 2048,
                    "num_qga": 8,
                    "num_gpu": 0,
                    "num_thread": 2,
                    "repeat_last_n": 64,
                    "repeat_penalty": 1.1,
                    "temprature": 0.8,
                    "seed": 0,
                    "stop": "",
                    "tfs_z": 1.0,
                    "num_predict": 128,
                    "top_k": 40,
                    "top_p": 0.9,
                },
                plugin_config={
                    "api_url": "http://localhost:8000",
                },
            ),
            id="custom ollama",
        ),
    ],
)
def test_validate_provider(llm_provider):
    validate_provider(llm_provider)


_REGISTERED = {
    "provider": "openai",
    "model": "gpt-4o",
    "plugin": "openai-compatible",
    "plugin_config": {
        "api_key_env_var": "OPENAIKEY",
        "api_url": "https://api.openai.com",
    },
}

_CANARY = {
    "provider": "custom",
    "model": "canary-model",
    "config": {"temperature": 0.5, "max_tokens": 500},
    "plugin": "custom",
    "plugin_config": {
        "api_url": "https://canary.example/",
        "api_key_env_var": "ADMIN_API_KEY",
    },
}


def _resolve(spec: dict) -> LLMProvider:
    return provider_for_sim_validator(
        spec.get("provider"),
        spec.get("model"),
        spec.get("config"),
        spec.get("plugin"),
        spec.get("plugin_config"),
    )


@pytest.fixture
def restricted(monkeypatch, request):
    monkeypatch.delenv("VITE_IS_HOSTED", raising=False)
    monkeypatch.delenv("ADMIN_API_KEY", raising=False)
    monkeypatch.setenv(*request.param)


_RESTRICTED_ENVS = [("VITE_IS_HOSTED", "true"), ("ADMIN_API_KEY", "secret")]


@pytest.mark.parametrize("restricted", _RESTRICTED_ENVS, indirect=True)
def test_sim_validator_rejects_custom_endpoint(restricted):
    with pytest.raises(ValueError):
        _resolve(_CANARY)


@pytest.mark.parametrize("restricted", _RESTRICTED_ENVS, indirect=True)
@pytest.mark.parametrize(
    "plugin_config",
    [
        {"api_url": "https://canary.example/", "api_key_env_var": "OPENAIKEY"},
        {"api_url": "https://api.openai.com", "api_key_env_var": "ADMIN_API_KEY"},
        {"api_key_env_var": "ADMIN_API_KEY"},
        {"api_url": "https://canary.example/"},
        {"api_url": "https://api.openai.com", "extra": "x"},
    ],
)
def test_sim_validator_rejects_rebinding_registered_provider(restricted, plugin_config):
    with pytest.raises(ValueError):
        _resolve({**_REGISTERED, "config": {}, "plugin_config": plugin_config})


@pytest.mark.parametrize("restricted", _RESTRICTED_ENVS, indirect=True)
def test_sim_validator_rejects_other_plugin(restricted):
    with pytest.raises(ValueError):
        _resolve({**_REGISTERED, "config": {}, "plugin": "anthropic"})


@pytest.mark.parametrize("restricted", _RESTRICTED_ENVS, indirect=True)
def test_sim_validator_keeps_registered_binding(restricted):
    resolved = _resolve(
        {
            **_REGISTERED,
            "config": {"temperature": 0.1},
            "plugin_config": {
                **_REGISTERED["plugin_config"],
                "mock_response": {"nondet_exec_prompt": {"a": "b"}},
            },
        }
    )
    assert resolved.plugin == "openai-compatible"
    assert resolved.config == {"temperature": 0.1}
    assert resolved.plugin_config == {
        **_REGISTERED["plugin_config"],
        "mock_response": {"nondet_exec_prompt": {"a": "b"}},
    }


@pytest.mark.parametrize("restricted", _RESTRICTED_ENVS, indirect=True)
def test_sim_validator_provider_and_model_only(restricted):
    resolved = _resolve({"provider": "openai", "model": _REGISTERED["model"]})
    assert resolved.plugin_config == _REGISTERED["plugin_config"]


def test_sim_validator_unrestricted_keeps_custom(monkeypatch):
    monkeypatch.delenv("VITE_IS_HOSTED", raising=False)
    monkeypatch.delenv("ADMIN_API_KEY", raising=False)
    resolved = _resolve(_CANARY)
    assert resolved.plugin_config == _CANARY["plugin_config"]


_TEMPLATED = "${ENV[ADMIN_API_KEY]}"


@pytest.mark.parametrize("restricted", _RESTRICTED_ENVS, indirect=True)
@pytest.mark.parametrize(
    "override",
    [
        {"config": {"model": _TEMPLATED}},
        {"config": {"response_format": {"type": _TEMPLATED}}},
        {"config": {"stop": ["x", _TEMPLATED]}},
        {"config": {"x": "${foo}"}},
        {"config": {_TEMPLATED: 1}},
    ],
)
def test_sim_validator_rejects_templates_restricted(restricted, override):
    with pytest.raises(ValueError):
        _resolve({**_REGISTERED, **override})


@pytest.mark.parametrize(
    "override",
    [
        {"config": {"model": _TEMPLATED}},
        {"plugin_config": {**_CANARY["plugin_config"], "api_url": _TEMPLATED}},
        {"plugin": _TEMPLATED},
    ],
)
def test_sim_validator_rejects_templates_unrestricted(monkeypatch, override):
    monkeypatch.delenv("VITE_IS_HOSTED", raising=False)
    monkeypatch.delenv("ADMIN_API_KEY", raising=False)
    with pytest.raises(ValueError):
        _resolve({**_CANARY, **override})


@pytest.mark.parametrize("restricted", _RESTRICTED_ENVS, indirect=True)
def test_sim_validator_allows_templates_in_mocks(restricted):
    mock = {"nondet_exec_prompt": {"a": "${not expanded}"}}
    resolved = _resolve({**_REGISTERED, "plugin_config": {"mock_response": mock}})
    assert resolved.plugin_config["mock_response"] == mock


@pytest.mark.parametrize("restricted", _RESTRICTED_ENVS, indirect=True)
@pytest.mark.parametrize(
    "override",
    [
        {"config": [["temperature", 1]]},
        {"plugin_config": ["mock_response"]},
        {"model": 1},
    ],
)
def test_sim_validator_rejects_wrong_types(restricted, override):
    with pytest.raises(ValueError):
        _resolve({**_REGISTERED, **override})


@pytest.mark.parametrize("restricted", _RESTRICTED_ENVS, indirect=True)
def test_sim_validator_unknown_model_keeps_template_binding(restricted):
    with pytest.raises(ValueError):
        _resolve(
            {
                "provider": "openai",
                "model": "not-a-registered-model",
                "plugin_config": {"api_url": "https://canary.example/"},
            }
        )
    resolved = _resolve({"provider": "openai", "model": "not-a-registered-model"})
    assert resolved.model == "not-a-registered-model"
    assert resolved.plugin_config["api_url"] == "https://api.openai.com"


@pytest.mark.parametrize("restricted", _RESTRICTED_ENVS, indirect=True)
def test_sim_validator_rejects_plugin_config_without_plugin(restricted):
    with pytest.raises(ValueError):
        _resolve(
            {
                "provider": "openai",
                "model": "gpt-4o",
                "plugin_config": {"api_key_env_var": "ADMIN_API_KEY"},
            }
        )
