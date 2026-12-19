__all__ = ("Manager", "select_random_different_validator")

import asyncio
import typing
import contextlib
import dataclasses
import hashlib
import json
import os
import random

from copy import deepcopy

import backend.database_handler.validators_registry as vr
from backend.node.create_nodes.providers import caller_providers_restricted
from sqlalchemy.orm import Session

import backend.domain.types as domain
from loguru import logger


@dataclasses.dataclass
class SimulatorProvider:
    id: str
    model: str
    url: str
    plugin: str
    key_env: str


def select_random_different_validator(
    primary_validator: domain.Validator, all_validators: list[domain.Validator]
) -> domain.Validator | None:
    """
    Select a random validator for fallback with two-tier priority system.

    Priority 1: Different provider class from existing validators
    Priority 2: Same provider class, different model from existing validators

    Args:
        primary_validator: The current validator
        all_validators: List of all existing validators (user-configured)

    Returns:
        Fallback validator object, or None if no suitable fallback
    """
    primary_provider_class = primary_validator.llmprovider.provider
    primary_model = primary_validator.llmprovider.model

    # Priority 1: Different provider classes from existing validators
    different_provider_validators = [
        v
        for v in all_validators
        if (
            v.llmprovider.provider != primary_provider_class
            and v.address != primary_validator.address
        )
    ]

    if different_provider_validators:
        return random.choice(different_provider_validators)

    # Priority 2: Same provider class, different model from existing validators
    same_provider_different_model = [
        v
        for v in all_validators
        if (
            v.llmprovider.provider == primary_provider_class
            and v.llmprovider.model != primary_model
            and v.address != primary_validator.address
        )
    ]

    if same_provider_different_model:
        return random.choice(same_provider_different_model)

    # No suitable fallback found
    return None


class ModifiableValidatorsRegistryInterceptor(vr.ModifiableValidatorsRegistry):
    def __init__(self, parent: "Manager", *args, **kwargs):
        self._parent = parent
        super().__init__(*args, **kwargs)

    @vr.rollback_on_error
    async def create_validator(self, validator: vr.Validator) -> dict:
        async with self._parent.do_write():
            res = await super().create_validator(validator)
            self.session.commit()
            await self._parent._notify_validator_change("validator_created", res)
            return res

    @vr.rollback_on_error
    async def update_validator(
        self,
        new_validator: vr.Validator,
    ) -> dict:
        async with self._parent.do_write():
            res = await super().update_validator(new_validator)
            self.session.commit()
            await self._parent._notify_validator_change("validator_updated", res)
            return res

    @vr.rollback_on_error
    async def delete_validator(self, validator_address):
        async with self._parent.do_write():
            res = await super().delete_validator(validator_address)
            self.session.commit()
            await self._parent._notify_validator_change(
                "validator_deleted", {"address": validator_address}
            )
            return res

    @vr.rollback_on_error
    async def delete_all_validators(self):
        async with self._parent.do_write():
            res = await super().delete_all_validators()
            self.session.commit()
            await self._parent._notify_validator_change("all_validators_deleted", {})
            return res

    @vr.rollback_on_error
    async def batch_create_validators(
        self, validators: list[vr.Validator]
    ) -> list[dict]:
        """Create multiple validators in a batch with only one restart at the end."""
        async with self._parent.do_write():
            res = await super().batch_create_validators(validators)
            self.session.commit()
            await self._parent._notify_validator_change(
                "validator_created", {"count": len(res)}
            )
            return res

    @vr.rollback_on_error
    async def replace_all_validators(
        self, validators: list[vr.Validator]
    ) -> list[dict]:
        """Atomically replace all validators. Single DB commit, single Redis event."""
        async with self._parent.do_write():
            res = await super().replace_all_validators(validators)
            self.session.commit()
            await self._parent._notify_validator_change(
                "validators_replaced", {"count": len(res)}
            )
            return res


@dataclasses.dataclass
class SingleValidatorSnapshot:
    validator: domain.Validator
    genvm_host_data: typing.Any


@dataclasses.dataclass
class Snapshot:
    nodes: list[SingleValidatorSnapshot]


from backend.node.base import LLMConfig, Manager as GenVMManager


class NoActiveValidator(ValueError):
    """The deployment has no free active validator for a requested model."""


def _select_active_nodes(
    active: Snapshot, requested: list[domain.Validator]
) -> Snapshot:
    """Map each requested validator to a distinct active node of the same model."""
    selected: list[SingleValidatorSnapshot] = []
    used: set[str] = set()
    for validator in requested:
        spec = validator.llmprovider
        node = next(
            (
                n
                for n in active.nodes
                if n.validator.address not in used
                and n.validator.llmprovider.provider == spec.provider
                and n.validator.llmprovider.model == spec.model
            ),
            None,
        )
        if node is None:
            raise NoActiveValidator(
                f"No active validator available for {spec.provider} and {spec.model}"
            )
        used.add(node.validator.address)
        item = deepcopy(node)
        for key in ("mock_response", "mock_web_response"):
            if spec.plugin_config.get(key):
                item.genvm_host_data[key] = deepcopy(spec.plugin_config[key])
        selected.append(item)

    # A fallback outside the selection would run a model the caller did not ask
    # for, and the receipt could not attribute it.
    chosen = [item.validator for item in selected]
    for item in selected:
        fallback = (
            select_random_different_validator(item.validator, chosen)
            if len(chosen) > 1
            else None
        )
        item.validator.fallback_validator = fallback.address if fallback else None
        if fallback:
            item.genvm_host_data["fallback_llm_id"] = f"node-{fallback.address}"
        else:
            item.genvm_host_data.pop("fallback_llm_id", None)
    return Snapshot(nodes=selected)


def _registry_fingerprint(validators: list[dict]) -> str:
    """Return a stable identity for the validator configuration GenVM consumes."""

    relevant_fields = (
        "address",
        "stake",
        "provider",
        "model",
        "config",
        "plugin",
        "plugin_config",
    )
    canonical = [
        {field: validator.get(field) for field in relevant_fields}
        for validator in sorted(
            validators,
            key=lambda validator: str(validator.get("address") or "").lower(),
        )
    ]
    encoded = json.dumps(
        canonical,
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    ).encode()
    return hashlib.sha256(encoded).hexdigest()


class Manager:
    registry: vr.ModifiableValidatorsRegistry

    def __init__(
        self, validators_registry_session: Session, genvm_manager: GenVMManager
    ):
        self.genvm_manager = genvm_manager

        self._cached_snapshot = None
        self._cached_registry_fingerprint: str | None = None

        self.registry = ModifiableValidatorsRegistryInterceptor(
            self, validators_registry_session
        )
        self._restart_llm_lock = asyncio.Lock()

    async def restart(self):
        # Fetches the validators from the database
        # creates the general Snapshot with:
        # - SingleValidatorSnapshot (validator, genvm_host_data)
        # - the genvm_config_path
        async with self._restart_llm_lock:
            # Read inside the lock. A delayed event must not overwrite a newer
            # snapshot that another restart loaded while this coroutine waited.
            registry_validators = self.registry.get_all_validators()
            registry_fingerprint = _registry_fingerprint(registry_validators)
            # Registers all the validators providers and models to the LLM
            # module. Redis delivers one notification per mutation and those
            # notifications can lag behind the database. Avoid stopping a
            # healthy module for a state that is already loaded.
            if (
                self._cached_snapshot is not None
                and self._cached_registry_fingerprint == registry_fingerprint
            ):
                logger.info("Validator registry is already loaded; skipping restart")
                return
            new_validators = await self._get_snap_from_registry(registry_validators)
            await self._change_providers_from_snapshot_locked(new_validators)
            self._cached_registry_fingerprint = registry_fingerprint

    async def _get_snap_from_registry(
        self, cur_validators_as_dict: list[dict] | None = None
    ) -> Snapshot:
        if cur_validators_as_dict is None:
            cur_validators_as_dict = self.registry.get_all_validators()
        logger.info(
            f"ValidatorManager retrieved {len(cur_validators_as_dict)} validators from registry",
        )
        validators = [domain.Validator.from_dict(i) for i in cur_validators_as_dict]
        snapshot = await self._get_snap_from_validators(validators)
        logger.info(
            f"ValidatorManager created snapshot with {len(snapshot.nodes)} validator nodes",
        )
        return snapshot

    async def _get_snap_from_validators(
        self, validators: list[domain.Validator]
    ) -> Snapshot:
        current_validators: list[SingleValidatorSnapshot] = []
        has_multiple_validators = len(validators) > 1

        for val in validators:
            host_data: dict[str, typing.Any] = {
                "studio_llm_id": f"node-{val.address}",
                "node_address": val.address,
            }
            if (
                "mock_response" in val.llmprovider.plugin_config
                and len(val.llmprovider.plugin_config["mock_response"]) > 0
            ):
                host_data["mock_response"] = val.llmprovider.plugin_config[
                    "mock_response"
                ]
            if (
                "mock_web_response" in val.llmprovider.plugin_config
                and len(val.llmprovider.plugin_config["mock_web_response"]) > 0
            ):
                host_data["mock_web_response"] = val.llmprovider.plugin_config[
                    "mock_web_response"
                ]
            if val.llmprovider.plugin == "custom" and caller_providers_restricted():
                # A shared deployment never resolves a credential into host data,
                # which travels with the transaction and its receipts.
                logger.error(
                    f"Validator {val.address} uses the custom plugin, which is not "
                    "supported on a shared deployment; its LLM calls will fail"
                )
                val.llmprovider.plugin = "openai-compatible"
            elif val.llmprovider.plugin == "custom":
                plugin_config = {
                    str(k): str(v) for k, v in val.llmprovider.plugin_config.items()
                }
                plugin_config["api_key_env_var"] = str(
                    os.getenv(val.llmprovider.plugin_config["api_key_env_var"])
                )

                host_data["custom_plugin_data"] = {
                    "model": str(val.llmprovider.model),
                    "config": {
                        str(k): str(v) if isinstance(v, (int, float, bool)) else v
                        for k, v in val.llmprovider.config.items()
                    },
                    "plugin_config": plugin_config,
                }
                val.llmprovider.plugin = (
                    "openai-compatible"  # so genvm thinks it is an implemented plugin
                )
            if has_multiple_validators:
                fallback_validator = select_random_different_validator(val, validators)
                if fallback_validator:
                    host_data["fallback_llm_id"] = f"node-{fallback_validator.address}"
                    val.fallback_validator = fallback_validator.address

            current_validators.append(SingleValidatorSnapshot(val, host_data))
        return Snapshot(
            nodes=current_validators,
        )

    @contextlib.asynccontextmanager
    async def snapshot(self):
        # Acquire lock to ensure we don't read _cached_snapshot while it's being updated
        async with self._restart_llm_lock:
            if self._cached_snapshot is None:
                raise RuntimeError(
                    "Validators manager snapshot not initialized. "
                    "Ensure restart() was called successfully."
                )
            # Validator events are asynchronous across RPC and consensus
            # processes. The database commit is authoritative, so verify the
            # entire cached configuration before freezing a transaction's
            # selection pool. Checking only an empty cache misses partial
            # wipe/recreate states (for example a cached 4-of-5 pool).
            registry_validators = self.registry.get_all_validators()
            registry_fingerprint = _registry_fingerprint(registry_validators)
            if self._cached_registry_fingerprint != registry_fingerprint:
                fresh = await self._get_snap_from_registry(registry_validators)
                await self._change_providers_from_snapshot_locked(fresh)
                self._cached_registry_fingerprint = registry_fingerprint
            snap = deepcopy(self._cached_snapshot)
        yield snap

    @contextlib.asynccontextmanager
    async def temporal_snapshot(
        self, validators: list[domain.Validator], *, fallback_to_pool: bool = False
    ):
        if caller_providers_restricted():
            # A shared deployment serves every caller from one LLM module. Pick
            # already loaded backends into a request-private snapshot instead of
            # restarting that module with the caller's validators.
            async with self.snapshot() as active:
                try:
                    selected = _select_active_nodes(active, validators)
                except NoActiveValidator as exc:
                    if not fallback_to_pool:
                        raise
                    logger.warning(f"{exc}; using the deployment's validator pool")
                    selected = active
                yield selected
            return

        # Capture original snapshot while holding lock to avoid race condition
        async with self._restart_llm_lock:
            original_snapshot = deepcopy(self._cached_snapshot)

        temp_snapshot = await self._get_snap_from_validators(validators)
        await self._change_providers_from_snapshot(temp_snapshot)

        try:
            yield deepcopy(temp_snapshot)
        finally:
            if original_snapshot is not None:
                await self._change_providers_from_snapshot(original_snapshot)

    async def _change_providers_from_snapshot(self, snap: Snapshot):
        async with self._restart_llm_lock:
            await self._change_providers_from_snapshot_locked(snap)

    async def _change_providers_from_snapshot_locked(self, snap: Snapshot):
        new_providers: dict[str, LLMConfig] = {}

        for i in snap.nodes:
            key_env = i.validator.llmprovider.plugin_config["api_key_env_var"]

            logger.info(
                f"Configuring validator {i.validator.llmprovider} with LLM provider:"
            )

            use_max_completion_tokens = i.validator.llmprovider.config.get(
                "use_max_completion_tokens", False
            )

            new_providers[f"node-{i.validator.address}"] = {
                "models": {
                    i.validator.llmprovider.model: {
                        "supports_json": True,
                        "meta": {
                            "config": i.validator.llmprovider.config,
                        },
                        "use_max_completion_tokens": use_max_completion_tokens,
                    }
                },
                "enabled": True,
                "host": i.validator.llmprovider.plugin_config["api_url"],
                "provider": i.validator.llmprovider.plugin,
                "key": f"${{ENV[{key_env}]}}",
            }

        # Invalidate snapshot only after building config, not before.
        # If start_module fails, we preserve the previous snapshot so the
        # worker can keep processing transactions instead of going idle.
        previous_snapshot = self._cached_snapshot
        self._cached_snapshot = None
        try:
            await self.genvm_manager.stop_module("llm")
            new_llm_config = deepcopy(self.genvm_manager.llm_config_base)
            new_llm_config["backends"] = new_providers
            await self.genvm_manager.start_module(
                "llm", new_llm_config, {"allow_empty_backends": True}
            )
        except Exception:
            # Restore previous snapshot so the worker isn't permanently broken
            self._cached_snapshot = previous_snapshot
            logger.exception(
                "Failed to restart LLM module — restoring previous snapshot"
            )
            raise

        self._cached_snapshot = snap

    @contextlib.asynccontextmanager
    async def do_write(self):
        yield
        await self.restart()

    async def _notify_validator_change(self, event_type: str, data: dict):
        """
        Notify other services about validator changes via Redis.
        This is only called by RPC service (not consensus-worker).
        """
        import json
        import os
        import redis.asyncio as aioredis

        # Get Redis URL from environment
        redis_url = os.environ.get("REDIS_URL", "redis://redis:6379/0")

        try:
            # Create Redis client for publishing
            redis_client = aioredis.from_url(
                redis_url, encoding="utf-8", decode_responses=True
            )

            # Prepare message
            message = json.dumps(
                {
                    "event": event_type,
                    "data": data,
                }
            )

            # Publish to validator events channel for consensus-worker
            subscribers = await redis_client.publish("validator:events", message)

            # Close the client
            await redis_client.close()

            logger.info(
                f"Published validator change event: {event_type} to {subscribers} subscribers"
            )
        except Exception as e:
            logger.error(f"Failed to publish validator change event: {e}")
