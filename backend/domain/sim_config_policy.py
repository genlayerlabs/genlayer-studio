"""What a persisted transaction may carry in `sim_config` on a shared deployment.

`sim_config` is not covered by the transaction signature and changes how the
transaction executes, so it would decide state that everyone shares. `sim_call`
and `gen_call` persist nothing and are not restricted.
"""

from backend.domain.types import SimConfig
from backend.node.create_nodes.providers import caller_providers_restricted

# `genvm_executor_selector` has its own admission checks, and Studio itself pins
# it on child deployments.
_ALLOWED_KEYS = frozenset({"genvm_executor_selector"})


def disallowed_sim_config_key(sim_config: dict) -> str | None:
    """First key a caller may not set, or None. Null and `validators: []` are unset."""
    if not caller_providers_restricted():
        return None
    for key, value in sim_config.items():
        if key in _ALLOWED_KEYS or value is None:
            continue
        if key == "validators" and value == []:
            continue
        return key
    return None


def executable_sim_config(sim_config: SimConfig | None) -> SimConfig | None:
    """The part of a stored `sim_config` that may take effect.

    Admission rejects the rest, but rows stored before it did may still carry it.
    """
    if sim_config is None or not caller_providers_restricted():
        return sim_config
    if not sim_config.genvm_executor_selector:
        return None
    return SimConfig(
        validators=[],
        genvm_executor_selector=sim_config.genvm_executor_selector,
        genvm_executor_selector_inferred=sim_config.genvm_executor_selector_inferred,
    )
