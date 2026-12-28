"""JSON-RPC endpoint dispatcher backed by FastAPI dependencies."""

from __future__ import annotations

import inspect
import logging
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from fastapi import params
from fastapi.dependencies.utils import get_dependant, solve_dependencies
from fastapi.requests import Request
from pydantic import BaseModel, ConfigDict
from sqlalchemy.exc import SQLAlchemyError
from starlette.concurrency import run_in_threadpool

from backend.protocol_rpc.exceptions import (
    InternalError,
    InvalidParams,
    JSONRPCError,
    MethodNotFound,
)
from backend.errors.errors import InvalidAddressError, InvalidTransactionError
from backend.protocol_rpc.message_handler.fastapi_handler import MessageHandler
from backend.protocol_rpc.message_handler.base import CLIENT_SESSION_ID_CTX
from backend.protocol_rpc.message_handler.types import EventScope, EventType, LogEvent
from backend.protocol_rpc.message_handler.method_utils import (
    extract_account_address_from_rpc,
    extract_transaction_hash_from_rpc,
)

# Params and result fields that carry credentials. RPC log events are published
# to websocket channels that any client can subscribe to, so these never leave
# the server.
SECRET_FIELDS = frozenset({"admin_key", "api_key"})
REDACTED = "[REDACTED]"


def _redact_params_for_log(
    params: Any, user_parameters: List[inspect.Parameter]
) -> Any:
    """Mask secret params, whether passed by name or by position."""
    if isinstance(params, dict):
        return {
            key: REDACTED if key in SECRET_FIELDS else value
            for key, value in params.items()
        }
    if isinstance(params, list):
        names = [parameter.name for parameter in user_parameters]
        return [
            REDACTED if index < len(names) and names[index] in SECRET_FIELDS else value
            for index, value in enumerate(params)
        ]
    return params


def _redact_result_for_log(result: Any) -> Any:
    if isinstance(result, dict):
        return {
            key: REDACTED if key in SECRET_FIELDS else value
            for key, value in result.items()
        }
    return result


def _truncate_params_for_log(params: Any) -> Any:
    """
    Truncate long parameter values for logging.

    If params string representation is longer than 1000 characters,
    only keep the first and last 500 characters.
    """
    params_str = str(params)
    if len(params_str) > 1000:
        return params_str[:500] + "..." + params_str[-500:]
    return params


def _truncate_result_for_log(result: Any) -> Any:
    """
    Truncate long result values for logging.

    If result string representation is longer than 1000 characters,
    only keep the first and last 500 characters.
    """
    result_str = str(result)
    if len(result_str) > 1000:
        return result_str[:500] + "..." + result_str[-500:]
    return result


@dataclass(slots=True)
class LogPolicy:
    """Policy for logging RPC endpoint calls.

    Attributes:
        log_request: Log when method is called
        log_success: Log successful responses
        log_failure: Log errors (always at ERROR level regardless of log_level)
        log_level: Log level for request/success logs (INFO or DEBUG)
    """

    log_request: bool = True
    log_success: bool = True
    log_failure: bool = True
    log_level: EventType = EventType.INFO

    @classmethod
    def debug(cls) -> "LogPolicy":
        """Create a policy that logs at DEBUG level (for high-frequency/polling methods)."""
        return cls(log_level=EventType.DEBUG)

    @classmethod
    def sensitive(cls) -> "LogPolicy":
        """Create a policy that never logs params or results (they carry secrets)."""
        return cls(log_request=False, log_success=False)


@dataclass(slots=True)
class RPCEndpointDefinition:
    name: str
    handler: Any
    description: Optional[str] = None
    log_policy: LogPolicy = field(default_factory=LogPolicy)


class JSONRPCRequest(BaseModel):
    jsonrpc: str = "2.0"
    method: str
    params: Any | None = None
    id: Any | None = None


class JSONRPCResponse(BaseModel):
    model_config = ConfigDict(exclude_none=True)

    jsonrpc: str = "2.0"
    result: Any | None = None
    error: Optional[Dict[str, Any]] = None
    id: Any | None = None


@dataclass(slots=True)
class RegisteredEndpoint:
    definition: RPCEndpointDefinition
    dependant: Any
    user_parameters: List[inspect.Parameter]


class RPCEndpointManager:
    """Executes RPC handlers using FastAPI's dependency resolution."""

    def __init__(
        self,
        logger: MessageHandler,
        dependency_overrides_provider: Any,
    ) -> None:
        self._logger = logger
        self._dependency_overrides_provider = dependency_overrides_provider
        self._endpoints: Dict[str, RegisteredEndpoint] = {}

    def register(self, definition: RPCEndpointDefinition) -> None:
        if definition.name in self._endpoints:
            raise ValueError(f"RPC method already registered: {definition.name}")

        signature = inspect.signature(definition.handler)
        user_parameters: List[inspect.Parameter] = []

        for parameter in signature.parameters.values():
            if isinstance(parameter.default, params.Depends):
                continue
            user_parameters.append(parameter)

        dependant = get_dependant(
            path=f"/rpc/{definition.name}", call=definition.handler
        )

        self._endpoints[definition.name] = RegisteredEndpoint(
            definition=definition,
            dependant=dependant,
            user_parameters=user_parameters,
        )

    def has_method(self, name: str) -> bool:
        return name in self._endpoints

    async def invoke(
        self,
        request: JSONRPCRequest,
        fastapi_request: Request,
    ) -> JSONRPCResponse:
        registered = self._endpoints.get(request.method)
        if not registered:
            raise MethodNotFound(request.method)

        definition = registered.definition
        should_log = self._should_log(request.method, definition.log_policy)

        # Attempt to extract context for routing logs
        account_address = extract_account_address_from_rpc(
            request.method, request.params
        )
        transaction_hash = extract_transaction_hash_from_rpc(
            request.method, request.params
        )
        client_session_id = fastapi_request.headers.get("x-session-id", "") or None
        token = CLIENT_SESSION_ID_CTX.set(client_session_id or "")
        session_logger = (
            self._logger.with_client_session(client_session_id)
            if client_session_id
            else self._logger
        )
        # Redact before truncating: truncation turns params into a string.
        log_params = _truncate_params_for_log(
            _redact_params_for_log(request.params, registered.user_parameters)
        )

        try:
            if should_log and definition.log_policy.log_request:
                session_logger.send_message(
                    LogEvent(
                        name="endpoint_call",
                        type=definition.log_policy.log_level,
                        scope=EventScope.RPC,
                        message=f"RPC method called: {request.method}",
                        data={
                            "method": request.method,
                            "params": log_params,
                        },
                        account_address=account_address,
                        client_session_id=client_session_id,
                        transaction_hash=transaction_hash,
                    )
                )

            try:
                result = await self._call_endpoint(
                    registered,
                    request,
                    fastapi_request,
                    session_logger,
                    client_session_id,
                )
                response = JSONRPCResponse(jsonrpc="2.0", result=result, id=request.id)

                if should_log and definition.log_policy.log_success:
                    session_logger.send_message(
                        LogEvent(
                            name="endpoint_success",
                            type=definition.log_policy.log_level,
                            scope=EventScope.RPC,
                            message=f"RPC method completed: {request.method}",
                            data={
                                "method": request.method,
                                "params": log_params,
                                "result": _truncate_result_for_log(
                                    _redact_result_for_log(result)
                                ),
                            },
                            account_address=account_address,
                            client_session_id=client_session_id,
                            transaction_hash=transaction_hash,
                        )
                    )
                return response
            except JSONRPCError as exc:
                if should_log and definition.log_policy.log_failure:
                    session_logger.send_message(
                        LogEvent(
                            name="endpoint_error",
                            type=EventType.ERROR,
                            scope=EventScope.RPC,
                            message=f"Error in {request.method}: {exc.message}",
                            data={
                                "method": request.method,
                                "code": exc.code,
                                "error_data": getattr(exc, "data", None),
                            },
                            account_address=account_address,
                            client_session_id=client_session_id,
                            transaction_hash=transaction_hash,
                        )
                    )
                return JSONRPCResponse(
                    jsonrpc="2.0", error=exc.to_dict(), id=request.id
                )
            except (InvalidAddressError, InvalidTransactionError) as exc:
                # Domain validation errors → JSON-RPC invalid params
                rpc_err = InvalidParams(message=str(exc))
                return JSONRPCResponse(
                    jsonrpc="2.0", error=rpc_err.to_dict(), id=request.id
                )
            except Exception as exc:  # pragma: no cover - safety net
                if should_log and definition.log_policy.log_failure:
                    # Tracebacks stay in server logs; clients only get the message.
                    logging.getLogger(__name__).exception(
                        "Unexpected error in %s", request.method
                    )
                    session_logger.send_message(
                        LogEvent(
                            name="endpoint_error",
                            type=EventType.ERROR,
                            scope=EventScope.RPC,
                            message=f"Unexpected error in {request.method}: {exc}",
                            data={"method": request.method},
                            account_address=account_address,
                            client_session_id=client_session_id,
                            transaction_hash=transaction_hash,
                        )
                    )
                # Database error text exposes SQL and schema; keep it in server logs only.
                internal = InternalError(
                    message=(
                        "Internal database error"
                        if isinstance(exc, SQLAlchemyError)
                        else str(exc)
                    )
                )
                return JSONRPCResponse(
                    jsonrpc="2.0", error=internal.to_dict(), id=request.id
                )
        finally:
            CLIENT_SESSION_ID_CTX.reset(token)

    async def _call_endpoint(
        self,
        registered: RegisteredEndpoint,
        request: JSONRPCRequest,
        fastapi_request: Request,
        session_logger: MessageHandler,
        client_session_id: str | None,
    ) -> Any:
        try:
            bound_arguments = self._bind_rpc_arguments(registered, request.params)
        except InvalidParams as exc:
            session_logger.send_message(
                LogEvent(
                    name="invalid_params_arguments",
                    type=EventType.ERROR,
                    scope=EventScope.RPC,
                    message=f"Argument binding failed for {request.method}: {exc}",
                    data={
                        "method": request.method,
                        "params": (
                            _redact_params_for_log(
                                request.params, registered.user_parameters
                            )
                            if registered.definition.log_policy.log_request
                            else None
                        ),
                    },
                    account_address=extract_account_address_from_rpc(
                        request.method, request.params
                    ),
                    client_session_id=client_session_id,
                )
            )
            raise

        # Fast-path: if there are no FastAPI dependencies required by the handler,
        # avoid solving dependencies (which expects a full ASGI request scope).
        if not registered.dependant.dependencies:
            call_kwargs = bound_arguments
            if "msg_handler" in call_kwargs:
                call_kwargs["msg_handler"] = session_logger
            result = await self._invoke_handler(registered.dependant.call, call_kwargs)
            if inspect.isawaitable(result):
                result = await result
            return result

        synthetic_body = bound_arguments or {}

        async with AsyncExitStack() as async_exit_stack:
            fastapi_request.scope["fastapi_inner_astack"] = async_exit_stack
            fastapi_request.scope["fastapi_function_astack"] = async_exit_stack
            solved = await solve_dependencies(
                request=fastapi_request,
                dependant=registered.dependant,
                body=synthetic_body,
                dependency_overrides_provider=self._dependency_overrides_provider,
                async_exit_stack=async_exit_stack,
                embed_body_fields=False,
            )
            values, errors = solved.values, solved.errors

            if errors:
                user_param_names = {param.name for param in registered.user_parameters}
                filtered_errors = []
                for error in errors:
                    loc = error.get("loc") if isinstance(error, dict) else None
                    if isinstance(loc, (tuple, list)) and loc:
                        location_scope = loc[0]
                        parameter_name = loc[-1] if len(loc) > 1 else None
                        if location_scope in {"query", "body", "form"} and (
                            parameter_name in user_param_names or len(loc) == 1
                        ):
                            continue
                    filtered_errors.append(error)

                if filtered_errors:
                    session_logger.send_message(
                        LogEvent(
                            name="invalid_params_dependency",
                            type=EventType.ERROR,
                            scope=EventScope.RPC,
                            message=f"Dependency resolution failed for {request.method}",
                            data={
                                "method": request.method,
                                "errors": filtered_errors,
                                "params": request.params,
                            },
                            account_address=extract_account_address_from_rpc(
                                request.method, request.params
                            ),
                            client_session_id=client_session_id,
                        )
                    )
                    raise InvalidParams(message=str(filtered_errors))

            call_kwargs = dict(values)
            if "msg_handler" in call_kwargs:
                call_kwargs["msg_handler"] = session_logger
            # FastAPI fills an omitted body parameter with the whole request body
            # when it is the handler's only one.
            for parameter in registered.user_parameters:
                if parameter.default is not inspect.Parameter.empty:
                    call_kwargs[parameter.name] = parameter.default
            call_kwargs.update(bound_arguments)
            if "msg_handler" in call_kwargs:
                call_kwargs["msg_handler"] = session_logger

            result = await self._invoke_handler(registered.dependant.call, call_kwargs)
            if inspect.isawaitable(result):
                result = await result
            return result

    @staticmethod
    async def _invoke_handler(handler: Any, kwargs: Dict[str, Any]) -> Any:
        # A sync pool checkout on the loop blocks the cleanup that returns connections.
        if inspect.iscoroutinefunction(handler):
            return await handler(**kwargs)
        return await run_in_threadpool(handler, **kwargs)

    def _bind_rpc_arguments(
        self,
        registered: RegisteredEndpoint,
        params: Any,
    ) -> Dict[str, Any]:
        user_parameters = registered.user_parameters
        user_param_names = [param.name for param in user_parameters]

        if params is None:
            provided: Dict[str, Any] = {}
        elif isinstance(params, list):
            provided = {}
            if len(params) > len(user_parameters):
                raise InvalidParams(message="Too many parameters provided")

            for value, parameter in zip(params, user_parameters):
                provided[parameter.name] = value

            missing_parameters = user_parameters[len(params) :]
            for parameter in missing_parameters:
                if parameter.default is inspect._empty:
                    raise InvalidParams(
                        message=f"Missing required parameter: {parameter.name}"
                    )
        elif isinstance(params, dict):
            provided = {}
            for key, value in params.items():
                if key not in user_param_names:
                    raise InvalidParams(message=f"Unexpected parameter: {key}")
                provided[key] = value
        else:
            if len(user_parameters) != 1:
                raise InvalidParams(
                    message="Positional params require a single argument"
                )
            provided = {user_parameters[0].name: params}

        for parameter in user_parameters:
            if parameter.name not in provided and parameter.default is inspect._empty:
                raise InvalidParams(
                    message=f"Missing required parameter: {parameter.name}"
                )

        return provided

    def _should_log(self, method: str, policy: LogPolicy) -> bool:
        """Check if logging is enabled for this method based on policy."""
        return policy.log_request or policy.log_success or policy.log_failure
