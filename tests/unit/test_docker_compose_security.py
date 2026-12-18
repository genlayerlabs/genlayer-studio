from pathlib import Path

import yaml


REPOSITORY_ROOT = Path(__file__).resolve().parents[2]


def _compose_ports(service: str) -> list[str]:
    compose = yaml.safe_load(
        (REPOSITORY_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    )
    return compose["services"][service]["ports"]


def test_postgres_is_bound_to_loopback_by_default():
    assert _compose_ports("postgres") == ["127.0.0.1:${DBHOSTPORT:-5432}:5432"]


def test_redis_is_bound_to_loopback_by_default():
    assert _compose_ports("redis") == ["127.0.0.1:${REDISPORT:-6379}:6379"]


def test_ollama_is_bound_to_loopback_by_default():
    assert _compose_ports("ollama") == ["127.0.0.1:11434:11434"]


def test_backend_keeps_dotenv_and_admin_credentials_scoped():
    services = yaml.safe_load(
        (REPOSITORY_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    )["services"]
    assert _compose_ports("jsonrpc") == [
        "127.0.0.1:${RPCHOSTPORT:-4000}:${RPCPORT:-4000}"
    ]
    for service in ("jsonrpc", "consensus-worker"):
        assert all(".env" not in mount for mount in services[service]["volumes"])
        assert "VALIDATORS_CONFIG_JSON" in services[service]["environment"]
    worker = services["consensus-worker"]["environment"]
    assert "ADMIN_API_KEY" not in worker
    assert worker["STUDIO_RESTRICT_PROVIDERS"] == "${ADMIN_API_KEY:+true}"
    assert (
        services["jsonrpc"]["environment"]["RATE_LIMIT_ENABLED"]
        == "${RATE_LIMIT_ENABLED:-true}"
    )


def test_traefik_has_only_tls_routes_and_no_docker_access():
    compose = yaml.safe_load((REPOSITORY_ROOT / "docker-compose.yml").read_text())
    proxy = compose["services"]["traefik"]
    assert not any("docker.sock" in path for path in proxy["volumes"])
    assert not any("8081" in port for port in proxy["ports"])
    routes = yaml.safe_load((REPOSITORY_ROOT / "traefik/tls.yml").read_text())["http"][
        "routers"
    ]
    assert all(
        "tls" in router and router["entryPoints"] == ["websecure"]
        for router in routes.values()
    )
    assert "/metrics" not in routes["jsonrpc"]["rule"]
