from copy import deepcopy
from functools import lru_cache
import json
import os
from threading import Thread
from typing import List
import socket

from jsonschema import Draft202012Validator, validate

from backend.domain.types import LLMProvider

current_directory = os.path.dirname(os.path.abspath(__file__))
schema_file = os.path.join(current_directory, "providers_schema.json")
default_providers_folder = os.path.join(current_directory, "default_providers")

default_providers_cache: List[LLMProvider] = []


def is_ollama_available() -> bool:
    """Check if Ollama service is available by attempting to connect to it."""
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.settimeout(1)
        result = sock.connect_ex(("ollama", int(os.getenv("OLAMAPORT", "11434"))))
        sock.close()
        return result == 0
    except:
        return False


def get_schema() -> dict:
    with open(schema_file, "r") as f:
        schema = json.loads(f.read())

    Draft202012Validator.check_schema(schema)
    return schema


def validate_provider(provider: LLMProvider):
    # Convert to JSON
    provider_dict = vars(provider).copy()
    provider_dict.pop("id", None)

    # Check against schema
    schema = get_schema()
    try:
        validate(instance=provider_dict, schema=schema)
    except Exception as e:
        raise ValueError(f"Error validating provider: {e}")


def _to_domain(provider: dict) -> LLMProvider:
    return LLMProvider(
        id=None,
        provider=provider["provider"],
        model=provider["model"],
        config=provider["config"],
        plugin=provider["plugin"],
        plugin_config=provider["plugin_config"],
    )


def get_default_providers() -> List[LLMProvider]:
    global default_providers_cache
    if default_providers_cache:
        return default_providers_cache

    schema = get_schema()

    files = [
        os.path.join(default_providers_folder, filename)
        for filename in os.listdir(default_providers_folder)
        if filename.endswith(".json")
    ]

    providers = []
    ollama_available = is_ollama_available()
    for file in files:
        with open(file, "r") as f:
            provider = json.loads(f.read())
        if ollama_available or provider["provider"] != "ollama":
            try:
                validate(instance=provider, schema=schema)
            except Exception as e:
                raise ValueError(
                    f"Error validating file {file}, provider {provider}: {e}"
                )

            providers.append(_to_domain(provider))

    default_providers_cache = providers
    return providers


# Start in another thread to avoid blocking the main thread
thread = Thread(target=get_default_providers, args=())
thread.start()


def get_default_provider_for(provider: str, model: str) -> LLMProvider:
    llm_providers = get_default_providers()
    matches = [
        llm_provider
        for llm_provider in llm_providers
        if llm_provider.provider == provider and llm_provider.model == model
    ]
    if not matches:
        # Fallback: use any existing provider config as template for the same provider
        provider_templates = [lp for lp in llm_providers if lp.provider == provider]
        if provider_templates:
            template = provider_templates[0]
            return LLMProvider(
                provider=provider,
                model=model,
                config=deepcopy(template.config or {}),
                plugin=template.plugin,
                plugin_config=(deepcopy(template.plugin_config or {})),
            )
        raise ValueError(f"No default provider found for {provider} and {model}")
    if len(matches) > 1:
        raise ValueError(f"Multiple default providers found for {provider} and {model}")
    return deepcopy(matches[0])


_SIM_MOCK_KEYS = {"mock_response", "mock_web_response"}
_SIM_PLUGIN_CONFIG_KEYS = {"api_url", "api_key_env_var", *_SIM_MOCK_KEYS}


def caller_providers_restricted() -> bool:
    return (
        os.getenv("VITE_IS_HOSTED", "").strip().lower() in {"true", "1", "yes", "on"}
        or bool(os.getenv("ADMIN_API_KEY"))
        or os.getenv("STUDIO_RESTRICT_PROVIDERS") == "true"
    )


MAX_SIM_VALIDATORS = 8


def check_sim_validators(validators, *, transaction: bool) -> None:
    if not isinstance(validators, list) or len(validators) > MAX_SIM_VALIDATORS:
        raise ValueError(f"Expected at most {MAX_SIM_VALIDATORS} simulation validators")
    if transaction and validators and caller_providers_restricted():
        raise ValueError("Hosted transactions must use the server validator pool")


def _reject_templates(value, where: str) -> None:
    # genvm-manager expands `${...}` in every string of the LLM module config,
    # `${ENV[NAME]}` included
    if isinstance(value, str):
        if "${" in value:
            raise ValueError(f"{where} must not contain '${{'")
    elif isinstance(value, dict):
        for k, v in value.items():
            _reject_templates(k, where)
            _reject_templates(v, where)
    elif isinstance(value, list):
        for v in value:
            _reject_templates(v, where)


def validate_hosted_binding(provider: LLMProvider) -> None:
    """Check stored validators too, including rows predating the RPC policy."""
    _reject_templates(vars(provider), "validator")
    binding = (
        provider.provider,
        provider.plugin,
        provider.plugin_config.get("api_url"),
        provider.plugin_config.get("api_key_env_var"),
    )
    allowed = [
        (
            p.provider,
            p.plugin,
            p.plugin_config.get("api_url"),
            p.plugin_config.get("api_key_env_var"),
        )
        for p in get_default_providers()
    ]
    # Deployment-managed routing differs from the local router preset.
    allowed.append(
        (
            "llm-router",
            "openai-compatible",
            "https://router.ygr.ai",
            "LLM_ROUTER_API_KEY",
        )
    )
    allowed.append(
        (
            "llm-router",
            "openai-compatible",
            "https://api.unhardcoded.com",
            "UNHARDCODED_API_KEY",
        )
    )
    if provider.plugin == "custom" or binding not in allowed:
        raise ValueError("Untrusted hosted validator binding")


@lru_cache(maxsize=1)
def _deployment_models(raw: str) -> dict[tuple[str, str], LLMProvider]:
    """Use only operator-defined models when the RPC deployment provides them."""
    models = {}
    for row in json.loads(raw):
        spec = get_default_provider_for(row["provider"], row["model"])
        for name in ("plugin", "plugin_config", "config"):
            if row.get(name) is not None:
                setattr(spec, name, row[name])
        validate_hosted_binding(spec)
        models[(spec.provider, spec.model)] = spec
    return models


def hosted_models() -> dict[tuple[str, str], LLMProvider]:
    raw = os.getenv("VALIDATORS_CONFIG_JSON")
    if raw:
        return _deployment_models(raw)
    return {(p.provider, p.model): p for p in get_default_providers()}


def provider_for_sim_validator(
    provider: str | None,
    model: str | None,
    config: dict | None,
    plugin: str | None,
    plugin_config: dict | None,
) -> LLMProvider:
    """
    Resolve the LLM provider of a request-defined (sim_config) validator

    On a shared deployment the endpoint and the API key variable always come from the
    registered provider: the backend resolves that variable and sends it to that endpoint
    """
    for name, value in (("config", config), ("plugin_config", plugin_config)):
        if value is not None and not isinstance(value, dict):
            raise ValueError(f"{name} must be an object")
    for name, value in (("provider", provider), ("model", model), ("plugin", plugin)):
        if value is not None and not isinstance(value, str):
            raise ValueError(f"{name} must be a string")
        _reject_templates(value, name)
    _reject_templates(config, "config")
    _reject_templates(
        {k: v for k, v in (plugin_config or {}).items() if k not in _SIM_MOCK_KEYS},
        "plugin_config",
    )
    if not caller_providers_restricted():
        if config is None or plugin is None or plugin_config is None:
            return get_default_provider_for(provider, model)
        llm_provider = LLMProvider(
            provider=provider,
            model=model,
            config=config,
            plugin=plugin,
            plugin_config=plugin_config,
        )
        validate_provider(llm_provider)
        return llm_provider

    registered = hosted_models().get((provider, model))
    if registered is None:
        raise ValueError("Model is not registered")
    if config and config != registered.config:
        if set(config) - {"temperature", "max_tokens"}:
            raise ValueError("Unsupported model options")
        temperature = config.get("temperature", 1)
        limit = config.get("max_tokens", 1)
        if type(temperature) not in (float, int) or not 0 <= temperature <= 2:
            raise ValueError("Invalid temperature")
        if type(limit) is not int or not 1 <= limit <= 4096:
            raise ValueError("Invalid max_tokens")
    if plugin is not None and plugin != registered.plugin:
        raise ValueError(
            f"Plugin {plugin!r} is not registered for {provider} and {model}"
        )
    plugin_config = plugin_config or {}
    unknown = set(plugin_config) - _SIM_PLUGIN_CONFIG_KEYS
    if unknown:
        raise ValueError(f"Unsupported plugin_config keys: {sorted(unknown)}")
    for key in ("api_url", "api_key_env_var"):
        if key in plugin_config and plugin_config[key] != registered.plugin_config.get(
            key
        ):
            raise ValueError(
                f"plugin_config.{key} does not match the registered provider"
            )

    llm_provider = LLMProvider(
        provider=registered.provider,
        model=registered.model,
        config=deepcopy(registered.config if config is None else config),
        plugin=registered.plugin,
        plugin_config={**deepcopy(registered.plugin_config), **plugin_config},
    )
    validate_provider(llm_provider)
    return llm_provider


# TODO: We could merge part of this logic of getting the available providers by loading the plugins. The plugins could have methods like `is_available` and `get_available_models` that would simplify this logic.
def create_random_providers(amount: int) -> list[LLMProvider]:
    """
    Not being used at the moment, left here for future reference.
    Creates random providers deriving them from the json schema.
    Internally uses hypothesis to generate the data, which is hacky since it's meant to be a testing library.
    """
    from hypothesis import HealthCheck, given, settings
    from hypothesis.errors import HypothesisDeprecationWarning
    from hypothesis_jsonschema import from_schema
    import warnings

    return_value = []

    with warnings.catch_warnings():  # Catch warnings from hypothesis telling us to not use it for this purpose
        warnings.simplefilter(
            "ignore", HypothesisDeprecationWarning
        )  # Disable the warning about using the deprecated `suppress_health_check` argument

        @settings(
            max_examples=amount, suppress_health_check=(HealthCheck.return_value,)
        )
        @given(
            from_schema(
                get_schema(),
            ),
        )
        def inner(value):
            nonlocal return_value  # Hypothesis `@given` wrapper doesn't allow us to return from the "test" function, so I'm using this closure to return the value
            provider = _to_domain(value)
            validate_provider(provider)
            return_value.append(provider)

    inner()  # Calling the function will fill the return_value list
    return return_value
