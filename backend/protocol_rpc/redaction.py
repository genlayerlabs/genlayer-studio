"""Redaction of provider credentials and validator private keys from RPC-facing payloads.

Receipts carry the executing validator's ``node_config`` (including its
``private_key``); anything that returns a receipt to a client must pass
through :func:`sanitize_rpc_private_keys`. Shared by the JSON-RPC endpoints and
the explorer REST API.
"""

import os
from typing import Any


def show_validator_private_keys_in_rpc() -> bool:
    return os.getenv("SHOW_VALIDATOR_PRIVATE_KEYS_IN_RPC", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def is_private_key_field(key: Any) -> bool:
    if not isinstance(key, str):
        return False
    normalized = key.replace("_", "").replace("-", "").lower()
    return normalized == "privatekey" or normalized.endswith("privatekey")


def sanitize_genvm_error(value: Any) -> Any:
    """Remove credentials from structured errors, including historic receipts."""
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            name = str(key).replace("_", "").replace("-", "").lower()
            if "key" in name or name in {"customplugindata", "authorization"}:
                continue
            if name in {"primaryerror", "fallbackerror"} and isinstance(item, dict):
                # Old provider responses can echo credentials in arbitrary text.
                item = {
                    k: v
                    for k, v in item.items()
                    if k in {"model", "provider", "status"}
                }
            result[key] = sanitize_genvm_error(item)
        return result
    if isinstance(value, list):
        return [sanitize_genvm_error(item) for item in value]
    if isinstance(value, tuple):
        return tuple(sanitize_genvm_error(item) for item in value)
    return value


def sanitize_rpc_private_keys(value: Any) -> Any:
    """The local validator-key opt-in never applies to GenVM errors."""
    show_private_keys = show_validator_private_keys_in_rpc()

    def sanitize(data: Any) -> Any:
        if isinstance(data, dict):
            return {
                key: (
                    sanitize_genvm_error(item) if key == "raw_error" else sanitize(item)
                )
                for key, item in data.items()
                if show_private_keys or not is_private_key_field(key)
            }
        if isinstance(data, list):
            return [sanitize(item) for item in data]
        if isinstance(data, tuple):
            return tuple(sanitize(item) for item in data)
        return data

    return sanitize(value)
