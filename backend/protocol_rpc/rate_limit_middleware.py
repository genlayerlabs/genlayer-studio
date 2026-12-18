"""FastAPI middleware for API key rate limiting on the /api endpoint."""

from __future__ import annotations

import logging
import os
from ipaddress import ip_address, ip_network
from typing import Optional

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from backend.protocol_rpc.exceptions import RateLimitExceeded
from backend.protocol_rpc.rate_limit_methods import classify_rpc_body
from backend.node.create_nodes.providers import caller_providers_restricted
from backend.protocol_rpc.rate_limiter import (
    CALLER_ID,
    RateLimiterService,
    RateLimitUsage,
)

logger = logging.getLogger(__name__)

# Keys may be supplied either as an X-API-Key header or as a single path
# segment (`/api/glk_...`). The path form exists because the EVM toolchain —
# MetaMask's "Add network", `foundry.toml`, `--rpc-url`, most viem/ethers
# setups — accepts one URL string and offers no way to attach a header. Every
# major RPC provider puts the key in the URL for that reason. Header-only
# forced at least one integrator to plan a reverse proxy whose entire job was
# turning a URL into a header.
API_PATH = "/api"
API_KEY_PREFIX = "glk_"


def _rpc_path_segment(path: str) -> Optional[str]:
    """Return the single path segment under /api/, or None if not that shape."""
    if not path.startswith(API_PATH + "/"):
        return None
    segment = path[len(API_PATH) + 1 :]
    if not segment or "/" in segment:
        return None
    return segment


DEFAULT_TRUSTED_PROXY_CIDRS = ("127.0.0.1/32", "::1/128")


def _load_trusted_proxy_networks():
    raw = os.environ.get(
        "RATE_LIMIT_TRUSTED_PROXIES",
        ",".join(DEFAULT_TRUSTED_PROXY_CIDRS),
    )
    networks = []
    for value in raw.split(","):
        value = value.strip()
        if not value:
            continue
        try:
            networks.append(ip_network(value, strict=False))
        except ValueError:
            logger.warning("Ignoring invalid RATE_LIMIT_TRUSTED_PROXIES entry")
    return tuple(networks)


class RateLimitMiddleware(BaseHTTPMiddleware):
    """Intercepts /api requests to enforce tiered rate limits."""

    def __init__(self, app, dispatch=None):
        super().__init__(app, dispatch=dispatch)
        self._trusted_proxy_networks = _load_trusted_proxy_networks()

    async def dispatch(self, request: Request, call_next) -> Response:
        # Cover Explorer reads and every
        # path the /api/{api_key} route can match, not just key-shaped ones —
        # anything the route serves but this misses would be an unlimited,
        # unauthenticated RPC endpoint.
        explorer = request.method == "GET" and request.url.path.startswith(
            "/api/explorer/"
        )
        if not explorer and (
            not self._is_rpc_path(request.url.path) or request.method != "POST"
        ):
            return await call_next(request)

        rate_limiter: Optional[RateLimiterService] = getattr(
            request.app.state, "rate_limiter", None
        )
        client_ip = self._client_ip(request)
        try:
            ip = ip_address(client_ip)
            if ip.version == 6:
                client_ip = str(ip.ipv4_mapped or ip_network((ip, 64), strict=False))
        except ValueError:
            client_ip = "unknown"

        async def forward():
            key_id = getattr(request.state, "api_key_id", None)
            identity = f"key:{key_id}" if isinstance(key_id, int) else f"ip:{client_ip}"
            token = CALLER_ID.set(identity)
            try:
                return await call_next(request)
            finally:
                CALLER_ID.reset(token)

        if rate_limiter is None:
            if caller_providers_restricted():
                return JSONResponse(
                    status_code=503,
                    content={"detail": "Service temporarily unavailable"},
                )
            return await forward()

        api_key = self._api_key(request)
        if not rate_limiter.enabled:
            await self._identify_api_key(request, rate_limiter, api_key)
            return await forward()

        is_cheap_read, cost = (True, 1) if explorer else await self._classify(request)

        usage: Optional[RateLimitUsage] = None
        try:
            usage = await rate_limiter.check_rate_limit(
                api_key,
                client_ip,
                is_cheap_read=is_cheap_read,
                **({"cost": cost} if cost > 1 else {}),
            )
            if usage is not None:
                request.state.api_key_id = usage.api_key_id
        except RateLimitExceeded as exc:
            return JSONResponse(
                status_code=429,
                content={
                    "jsonrpc": "2.0",
                    "error": exc.to_dict(),
                    "id": None,
                },
                headers=self._denial_headers(exc),
            )
        except Exception:
            if caller_providers_restricted():
                logger.error("Hosted rate limiter unavailable")
                return JSONResponse(
                    status_code=503,
                    headers={"Retry-After": "5"},
                    content={
                        "jsonrpc": "2.0",
                        "id": None,
                        "error": {
                            "code": -32002,
                            "message": "Service temporarily unavailable",
                        },
                    },
                )
            logger.warning(
                "Rate limiter unavailable, allowing request through",
                exc_info=True,
            )
            await self._identify_api_key(
                request, rate_limiter, api_key, use_cache=False
            )

        response = await forward()
        if usage is not None:
            response.headers.update(usage.as_headers())
        return response

    @staticmethod
    async def _identify_api_key(
        request: Request,
        rate_limiter: RateLimiterService,
        api_key: Optional[str],
        use_cache: bool = True,
    ) -> None:
        """Attribute the request to its key without metering; an unknown key is ignored."""
        if not api_key or not api_key.startswith(API_KEY_PREFIX):
            return
        try:
            if use_cache:
                key_id = await rate_limiter.resolve_api_key_id(api_key)
            else:
                key_id = await rate_limiter.resolve_api_key_id(api_key, use_cache=False)
            request.state.api_key_id = key_id
        except Exception:
            logger.warning(
                "Could not resolve API key for attribution",
                exc_info=True,
            )

    @staticmethod
    def _is_rpc_path(path: str) -> bool:
        return path == API_PATH or _rpc_path_segment(path) is not None

    @staticmethod
    def _api_key(request: Request) -> Optional[str]:
        """Resolve the API key from the path, falling back to the header.

        The path wins when both are present: it is what the caller typed into
        their tool, whereas a header may have been injected by an intermediary
        they cannot see.

        Only `glk_`-prefixed segments count as keys. A segment of some other
        shape is treated as no key at all rather than as a bad one, so it falls
        through to anonymous limits instead of erroring — while a mistyped real
        key still fails loudly as invalid, which is the confusing case worth
        being loud about.
        """
        segment = _rpc_path_segment(request.url.path)
        if segment and segment.startswith(API_KEY_PREFIX):
            return segment
        return request.headers.get("X-API-Key")

    async def _classify(self, request: Request) -> tuple[bool, int]:
        """Classify the request body, charging the stricter bucket on any doubt.

        Reading the body here is safe because Starlette's BaseHTTPMiddleware
        wraps the request in a _CachedRequest, which replays the buffered body
        downstream. Calling request.stream() instead would starve the route
        handler.
        """
        try:
            raw_body = await request.body()
        except Exception:
            logger.warning(
                "Could not read request body to classify rate limit bucket",
                exc_info=True,
            )
            return False, 1
        return classify_rpc_body(raw_body)

    @staticmethod
    def _denial_headers(exc: RateLimitExceeded) -> dict:
        data = exc.data if isinstance(exc.data, dict) else {}
        retry_after = data.get("retry_after_seconds", 60)
        headers = {"Retry-After": str(retry_after)}
        # An invalid API key is raised before any window is evaluated, so there
        # is no usage to report — only the windowed denials carry limits.
        if "limit" in data:
            headers.update(
                {
                    "X-RateLimit-Bucket": str(data.get("bucket", "standard")),
                    "X-RateLimit-Window": str(data.get("window", "")),
                    "X-RateLimit-Limit": str(data["limit"]),
                    "X-RateLimit-Remaining": "0",
                    "X-RateLimit-Reset": str(retry_after),
                }
            )
        return headers

    def _client_ip(self, request: Request) -> str:
        peer_host = request.client.host if request.client else "unknown"
        if not self._is_trusted_proxy(peer_host):
            return peer_host

        forwarded_for = request.headers.get("X-Forwarded-For")
        if forwarded_for:
            forwarded_ip = self._forwarded_client_ip(forwarded_for)
            if forwarded_ip is not None:
                return forwarded_ip

        real_ip = self._valid_ip_header(request.headers.get("X-Real-IP"))
        if real_ip:
            return real_ip

        return peer_host

    def _forwarded_client_ip(self, forwarded_for: str) -> Optional[str]:
        parsed = self._parse_forwarded_for(forwarded_for)
        for value, parsed_ip in reversed(parsed):
            if not self._is_trusted_ip(parsed_ip):
                return value
        if parsed:
            return parsed[0][0]
        return None

    def _parse_forwarded_for(self, forwarded_for: str) -> list[tuple[str, object]]:
        parsed = []
        for value in forwarded_for.split(","):
            value = value.strip()
            if not value:
                continue
            try:
                parsed.append((value, ip_address(value)))
            except ValueError:
                continue
        return parsed

    def _valid_ip_header(self, value: Optional[str]) -> Optional[str]:
        if not value:
            return None
        value = value.strip()
        try:
            ip_address(value)
        except ValueError:
            return None
        return value

    def _is_trusted_proxy(self, host: str) -> bool:
        try:
            return self._is_trusted_ip(ip_address(host))
        except ValueError:
            return False

    def _is_trusted_ip(self, parsed_ip) -> bool:
        return any(parsed_ip in network for network in self._trusted_proxy_networks)
