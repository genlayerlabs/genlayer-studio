"""WebSocket utilities backed by Starlette Broadcast channels."""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets

from backend.node.create_nodes.providers import caller_providers_restricted
from contextlib import suppress
from typing import Any, Awaitable, Callable, Dict

from fastapi import WebSocket
from fastapi.websockets import WebSocketDisconnect

from backend.protocol_rpc.broadcast import Broadcast

GLOBAL_CHANNEL = "__broadcast__"


_connections = asyncio.Semaphore(512)
_PUBLIC_TOPIC = re.compile(r"0x(?:[0-9a-fA-F]{40}|[0-9a-fA-F]{64})")
MAX_SUBSCRIPTIONS = 128


def _public_event(message: str) -> str | None:
    """Public ledger subscriptions carry notifications, never execution logs."""
    event = json.loads(message)
    name, item = event.get("event"), event.get("data")
    if not isinstance(item, dict) or not isinstance(item.get("data"), dict):
        return None
    data = item["data"]
    if name in {"transaction_status_updated", "transaction_appeal_updated"}:
        payload = {"hash": data.get("hash")}
    elif name == "deployed_contract":
        payload = {"id": data.get("id"), "data": {"state": "{}"}}
    else:
        return None
    return json.dumps(
        {
            "event": name,
            "data": {
                "name": name,
                "transaction_hash": item.get("transaction_hash"),
                "data": payload,
            },
        }
    )


async def _forward_messages(
    websocket: WebSocket, subscriber: Any, *, public: bool = False
) -> None:
    """Forward broadcast messages to the websocket client."""
    try:
        async for event in subscriber:
            message = _public_event(event.message) if public else event.message
            if message is not None:
                await websocket.send_text(message)
    except asyncio.CancelledError:  # Expected during shutdown/unsubscribe
        raise
    except Exception:
        # Ignore send failures caused by client disconnection.
        # This covers WebSocketDisconnect, RuntimeError, ClientDisconnected (uvicorn),
        # ConnectionClosedError (websockets), IncompleteReadError (asyncio), etc.
        pass


async def websocket_handler(websocket: WebSocket, broadcast: Broadcast) -> None:
    """Primary WebSocket handler supporting subscribe/unsubscribe semantics."""
    origin = websocket.headers.get("origin")
    hosted = caller_providers_restricted()
    if hosted and origin:
        allowed = os.getenv("STUDIO_WS_ORIGINS", "").split(",")
        same_origin = origin == "https://" + websocket.headers.get("host", "")
        if not same_origin and origin not in allowed:
            await websocket.close(code=1008)
            return
    if _connections.locked():
        await websocket.close(code=1013)
        return
    async with _connections:
        await _serve_connection(websocket, broadcast, hosted)


async def _serve_connection(
    websocket: WebSocket, broadcast: Broadcast, hosted: bool
) -> None:
    await websocket.accept()
    session = secrets.token_urlsafe(32)

    subscriptions: Dict[str, Dict[str, Any]] = {}

    async def subscribe(channel: str) -> None:
        if channel in subscriptions:
            return

        context = broadcast.subscribe(channel=channel)
        subscriber = await context.__aenter__()
        task = asyncio.create_task(
            _forward_messages(
                websocket, subscriber, public=hosted and channel != session
            )
        )
        subscriptions[channel] = {"context": context, "task": task}

    async def unsubscribe(channel: str) -> None:
        record = subscriptions.pop(channel, None)
        if not record:
            return

        task = record["task"]
        context = record["context"]

        task.cancel()
        with suppress(Exception):
            await context.__aexit__(None, None, None)
        with suppress(asyncio.CancelledError):
            await task

    async def cleanup() -> None:
        for channel in list(subscriptions.keys()):
            await unsubscribe(channel)

    try:
        await subscribe(session)
        if not hosted:
            await subscribe(GLOBAL_CHANNEL)
        await websocket.send_json({"event": "connect", "data": {"id": session}})
        while True:
            data = await websocket.receive_text()
            if len(data) > 16384:
                await websocket.close(code=1009)
                return

            try:
                message = json.loads(data)
            except json.JSONDecodeError:
                await websocket.send_json({"event": "error", "data": "Invalid JSON"})
                continue

            if not isinstance(message, dict):
                continue
            event = message.get("event")
            payload = message.get("data", {})

            if event == "subscribe":
                topics: list[str] | None
                if isinstance(payload, str):
                    topics = [payload]
                elif isinstance(payload, list) and all(
                    isinstance(item, str) for item in payload
                ):
                    topics = payload
                else:
                    topics = None

                if topics is None:
                    await websocket.send_json(
                        {
                            "event": "error",
                            "data": "Invalid subscribe payload; expected string or list of strings",
                        }
                    )
                    continue

                if (
                    len(topics) > MAX_SUBSCRIPTIONS
                    or len(set(topics).union(subscriptions)) > MAX_SUBSCRIPTIONS + 2
                    or any(
                        len(t) > 128 or (hosted and not _PUBLIC_TOPIC.fullmatch(t))
                        for t in topics
                    )
                ):
                    await websocket.send_json(
                        {"event": "error", "data": "Invalid subscription"}
                    )
                    continue
                for topic in topics:
                    await subscribe(topic)
                    await websocket.send_json(
                        {"event": "subscribed", "data": {"room": topic}}
                    )

            elif event == "unsubscribe":
                topics: list[str] | None
                if isinstance(payload, str):
                    topics = [payload]
                elif isinstance(payload, list) and all(
                    isinstance(item, str) for item in payload
                ):
                    topics = payload
                else:
                    topics = None

                if topics is None:
                    await websocket.send_json(
                        {
                            "event": "error",
                            "data": "Invalid unsubscribe payload; expected string or list of strings",
                        }
                    )
                    continue

                if len(topics) > MAX_SUBSCRIPTIONS:
                    continue
                for topic in topics:
                    await unsubscribe(topic)
                    await websocket.send_json(
                        {"event": "unsubscribed", "data": {"room": topic}}
                    )

            elif event == "ping":
                # Respond to ping with pong to keep connection alive
                await websocket.send_json(
                    {"event": "pong", "data": {"timestamp": payload.get("timestamp")}}
                )

            else:
                await websocket.send_json(
                    {"event": "message", "data": f"Received event: {event}"}
                )

    except WebSocketDisconnect:
        pass
    except Exception:
        # Handle ClientDisconnected (uvicorn), ConnectionClosedError (websockets),
        # and other exceptions raised when client disconnects during send operations.
        pass
    finally:
        await cleanup()


def create_emit_event_function(
    broadcast: Broadcast,
) -> Callable[[str, str, Any], Awaitable[None]]:
    """Expose a coroutine for publishing events to a broadcast channel."""

    async def emit_event(room: str, event: str, data: Any) -> None:
        payload = json.dumps({"event": event, "data": data})
        await broadcast.publish(channel=room, message=payload)

    return emit_event
