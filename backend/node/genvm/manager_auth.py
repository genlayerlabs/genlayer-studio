"""Bearer auth between Studio and the GenVM manager it starts.

Managers that support it take custom module configs only from authenticated
requests. Older managers ignore both the variable and the header.
"""

import os
import re
import secrets

TOKEN_ENV = "GVM_MANAGER_AUTH_TOKEN"

_ENV_TEMPLATE = re.compile(r"\$\{ENV\[([A-Za-z_][A-Za-z0-9_]*)\]\}")


def ensure_token() -> str:
    """Return the manager token, generating it on first use.

    It lives in the environment so that uvicorn workers, which share one manager
    port, inherit the same value from their parent.
    """
    token = os.environ.get(TOKEN_ENV)
    if not token:
        token = secrets.token_hex(32)
        os.environ[TOKEN_ENV] = token
    return token


def headers() -> dict[str, str]:
    return {"Authorization": f"Bearer {ensure_token()}"}


def resolve_key(key: str, env: dict[str, str]) -> str:
    """Resolve a `${ENV[NAME]}` key: `/llm/check` may treat fields as literals.

    `env` must be the manager's own environment, so this reaches nothing that the
    manager could not already expand.
    """
    match = _ENV_TEMPLATE.fullmatch(key)
    if match is None:
        return key
    name = match.group(1)
    return "" if name == TOKEN_ENV else env.get(name, "")
