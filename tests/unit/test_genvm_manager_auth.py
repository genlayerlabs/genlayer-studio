import pytest
import pytest_asyncio
from aiohttp import web

from backend.node import base as node_base
from backend.node.genvm import manager_auth
from backend.node.genvm.origin import base_host
from backend.protocol_rpc import health

TOKEN = "test-manager-token"


class _Logger:
    def __init__(self):
        self.entries = []

    def _log(self, message, **kwargs):
        self.entries.append((message, kwargs))

    info = error = debug = _log


@pytest_asyncio.fixture
async def manager(monkeypatch):
    """A manager that, like current GenVM, refuses every unauthenticated request."""
    monkeypatch.setenv(manager_auth.TOKEN_ENV, TOKEN)
    seen = []

    async def handle(request):
        if request.headers.get("Authorization") != f"Bearer {TOKEN}":
            return web.json_response({"error": "unauthorized"}, status=401)
        body = await request.json() if request.can_read_body else None
        seen.append((request.path, body))
        return web.json_response([] if request.path == "/llm/check" else {})

    app = web.Application()
    app.router.add_route("*", "/{path:.*}", handle)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]

    man = node_base.Manager()
    man.url = f"http://127.0.0.1:{port}"
    man.logger = _Logger()
    yield man, seen
    await runner.cleanup()


@pytest.mark.asyncio
async def test_module_requests_are_authenticated(manager):
    man, seen = manager
    await man.start_module("web", {"some": "config"})
    await man.stop_module("web")
    assert [path for path, _ in seen] == ["/module/start", "/module/stop"]


@pytest.mark.asyncio
async def test_health_probe_is_authenticated(manager, monkeypatch):
    man, _ = manager
    monkeypatch.setenv("GENVM_MANAGER_STATUS_URL", f"{man.url}/status")
    healthy, error, _ = await health._check_genvm_health()
    assert (healthy, error) == (True, None)


@pytest.mark.asyncio
async def test_websocket_upgrade_is_authenticated(manager):
    man, seen = manager
    # The stub answers the upgrade with a plain 200, so the handshake fails after
    # the credentials were accepted
    with pytest.raises(Exception):
        async with base_host.ManagerClient(man.url, headers=manager_auth.headers()):
            pass
    assert ("/ws", None) in seen


@pytest.mark.asyncio
async def test_llm_check_sends_the_resolved_key_and_logs_the_template(
    manager, monkeypatch
):
    man, seen = manager
    monkeypatch.setenv("VITE_IS_HOSTED", "true")
    monkeypatch.setenv("LLM_ROUTER_API_KEY", "test-provider-key")
    monkeypatch.setenv("DBPASSWORD", "test-db")

    def config(name):
        return {
            "host": "https://example.test",
            "model": "m",
            "provider": "openai-compatible",
            "key": f"${{ENV[{name}]}}",
        }

    await man.try_llms(
        [config("LLM_ROUTER_API_KEY"), config("DBPASSWORD")], prompt=None
    )

    keys = [c["key"] for c in seen[0][1]["configs"]]
    assert keys == ["test-provider-key", ""]
    assert "test-provider-key" not in repr(man.logger.entries)


def test_token_is_generated_once(monkeypatch):
    monkeypatch.setenv(manager_auth.TOKEN_ENV, "")
    token = manager_auth.ensure_token()
    assert len(token) == 64
    assert manager_auth.ensure_token() == token


def test_resolve_key_only_expands_a_whole_env_template():
    env = {"A": "secret", manager_auth.TOKEN_ENV: "token"}
    assert manager_auth.resolve_key("${ENV[A]}", env) == "secret"
    assert manager_auth.resolve_key("x${ENV[A]}", env) == "x${ENV[A]}"
    assert manager_auth.resolve_key(f"${{ENV[{manager_auth.TOKEN_ENV}]}}", env) == ""
