"""DB tests for live-state size lookup and storage quota admission."""

import pytest
from sqlalchemy import Engine, text
from sqlalchemy.orm import sessionmaker

from backend.protocol_rpc import endpoints
from backend.protocol_rpc.contract_storage_quota import (
    effective_daily_byte_limit,
    enforce_contract_storage_quota,
    live_state_column_size,
    snapshot_cost_bytes,
)
from eth_utils import to_checksum_address

from backend.protocol_rpc.exceptions import StorageQuotaExceeded

CONTRACT = to_checksum_address("0x" + "ab" * 20)


def _seed_state(session, address: str, payload: dict) -> None:
    session.execute(
        text(
            """
            INSERT INTO current_state (id, data, balance)
            VALUES (:id, CAST(:data AS jsonb), 0)
            """
        ),
        {"id": address, "data": __import__("json").dumps(payload)},
    )
    session.commit()


class MemoryRedis:
    def __init__(self):
        self.store = {}

    def eval(self, script, numkeys, quota_key, reservation_key, *args):
        if args:
            cost, limit, _ttl = map(int, args)
            used = self.store.get(quota_key, 0)
            if reservation_key in self.store:
                return [1, used, 0]
            if used > 0 and used + cost > limit:
                return [0, used, 0]
            self.store[quota_key] = used + cost
            self.store[reservation_key] = cost
            return [1, used + cost, 1]
        cost = self.store.pop(reservation_key, 0)
        self.store[quota_key] = max(0, self.store.get(quota_key, 0) - cost)
        return self.store[quota_key]

    def get(self, key):
        return self.store.get(key)


def test_missing_contract_returns_none(engine: Engine):
    Session_ = sessionmaker(bind=engine, expire_on_commit=False)
    with Session_() as session:
        assert live_state_column_size(session, CONTRACT) is None


def test_live_state_column_size_does_not_require_python_hydrate(engine: Engine):
    Session_ = sessionmaker(bind=engine, expire_on_commit=False)
    with Session_() as session:
        _seed_state(session, CONTRACT, {"k": "v" * 1000})
        size = live_state_column_size(session, CONTRACT)
        assert size is not None
        assert size > 0
        assert snapshot_cost_bytes(size) == size


def test_quota_disabled_when_env_unset(engine: Engine, monkeypatch):
    monkeypatch.delenv("MAX_CONTRACT_SNAPSHOT_BYTES_PER_DAY", raising=False)
    Session_ = sessionmaker(bind=engine, expire_on_commit=False)
    with Session_() as session:
        _seed_state(session, CONTRACT, {"blob": "x" * 5000})
        enforce_contract_storage_quota(session, CONTRACT, "disabled-tx")


def test_quota_rejects_after_first_write(engine: Engine, monkeypatch):
    monkeypatch.setenv("MAX_CONTRACT_SNAPSHOT_BYTES_PER_DAY", "50")
    Session_ = sessionmaker(bind=engine, expire_on_commit=False)

    redis = MemoryRedis()
    monkeypatch.setattr(
        "backend.protocol_rpc.contract_storage_quota._get_redis",
        lambda: redis,
    )
    with Session_() as session:
        _seed_state(session, CONTRACT, {"blob": "x" * 5000})
        enforce_contract_storage_quota(session, CONTRACT, "tx-1")
        with pytest.raises(StorageQuotaExceeded) as exc_info:
            enforce_contract_storage_quota(session, CONTRACT, "tx-2")
        assert exc_info.value.code == -32031
        assert exc_info.value.data["scope"] == "contract_storage"
        assert exc_info.value.data["address"] == CONTRACT
        assert "self-hosted" in exc_info.value.message.lower()


def _use_memory_redis(monkeypatch) -> MemoryRedis:
    redis = MemoryRedis()
    monkeypatch.setattr(
        "backend.protocol_rpc.contract_storage_quota._get_redis",
        lambda: redis,
    )
    return redis


@pytest.fixture
def admin_open(monkeypatch):
    """Local-dev admin mode: no ADMIN_API_KEY, not hosted."""
    monkeypatch.delenv("ADMIN_API_KEY", raising=False)
    monkeypatch.delenv("VITE_IS_HOSTED", raising=False)


def test_override_raises_limit_for_one_contract(
    engine: Engine, monkeypatch, admin_open
):
    monkeypatch.setenv("MAX_CONTRACT_SNAPSHOT_BYTES_PER_DAY", "50")
    _use_memory_redis(monkeypatch)
    other = to_checksum_address("0x" + "cd" * 20)
    Session_ = sessionmaker(bind=engine, expire_on_commit=False)
    with Session_() as session:
        _seed_state(session, CONTRACT, {"blob": "x" * 5000})
        _seed_state(session, other, {"blob": "x" * 5000})
        endpoints.admin_set_contract_storage_limit(
            session, address=CONTRACT.lower(), daily_bytes_limit=10**10
        )
        session.commit()

        for i in range(5):
            enforce_contract_storage_quota(session, CONTRACT, f"tx-{i}")

        enforce_contract_storage_quota(session, other, "other-1")
        with pytest.raises(StorageQuotaExceeded) as exc_info:
            enforce_contract_storage_quota(session, other, "other-2")
        assert exc_info.value.data["override"] is False


def test_unlimited_override_exempts_contract(engine: Engine, monkeypatch, admin_open):
    monkeypatch.setenv("MAX_CONTRACT_SNAPSHOT_BYTES_PER_DAY", "50")
    redis = _use_memory_redis(monkeypatch)
    Session_ = sessionmaker(bind=engine, expire_on_commit=False)
    with Session_() as session:
        _seed_state(session, CONTRACT, {"blob": "x" * 5000})
        result = endpoints.admin_set_contract_storage_limit(
            session, address=CONTRACT, daily_bytes_limit=None, description="viral app"
        )
        session.commit()
        assert result["unlimited"] is True
        assert result["description"] == "viral app"

        for i in range(5):
            assert enforce_contract_storage_quota(session, CONTRACT, f"tx-{i}") is None
        assert redis.store == {}


def test_override_can_lower_limit(engine: Engine, monkeypatch, admin_open):
    monkeypatch.setenv("MAX_CONTRACT_SNAPSHOT_BYTES_PER_DAY", str(10**9))
    _use_memory_redis(monkeypatch)
    Session_ = sessionmaker(bind=engine, expire_on_commit=False)
    with Session_() as session:
        _seed_state(session, CONTRACT, {"blob": "x" * 5000})
        endpoints.admin_set_contract_storage_limit(
            session, address=CONTRACT, daily_bytes_limit=10
        )
        session.commit()
        enforce_contract_storage_quota(session, CONTRACT, "tx-1")
        with pytest.raises(StorageQuotaExceeded) as exc_info:
            enforce_contract_storage_quota(session, CONTRACT, "tx-2")
        assert exc_info.value.data["limit"] == 10
        assert exc_info.value.data["override"] is True


def test_overrides_ignored_when_global_quota_disabled(
    engine: Engine, monkeypatch, admin_open
):
    monkeypatch.delenv("MAX_CONTRACT_SNAPSHOT_BYTES_PER_DAY", raising=False)
    Session_ = sessionmaker(bind=engine, expire_on_commit=False)
    with Session_() as session:
        endpoints.admin_set_contract_storage_limit(
            session, address=CONTRACT, daily_bytes_limit=10
        )
        session.commit()
        assert effective_daily_byte_limit(session, CONTRACT) == (None, False)


def test_removing_override_restores_global_limit(
    engine: Engine, monkeypatch, admin_open
):
    monkeypatch.setenv("MAX_CONTRACT_SNAPSHOT_BYTES_PER_DAY", "50")
    _use_memory_redis(monkeypatch)
    Session_ = sessionmaker(bind=engine, expire_on_commit=False)
    with Session_() as session:
        _seed_state(session, CONTRACT, {"blob": "x" * 5000})
        endpoints.admin_set_contract_storage_limit(
            session, address=CONTRACT, daily_bytes_limit=None
        )
        session.commit()
        enforce_contract_storage_quota(session, CONTRACT, "tx-1")
        enforce_contract_storage_quota(session, CONTRACT, "tx-2")

        assert endpoints.admin_remove_contract_storage_limit(
            session, address=CONTRACT
        ) == {"address": CONTRACT, "removed": True}
        session.commit()

        enforce_contract_storage_quota(session, CONTRACT, "tx-3")
        with pytest.raises(StorageQuotaExceeded):
            enforce_contract_storage_quota(session, CONTRACT, "tx-4")


def test_admin_set_updates_existing_override_and_lists(
    engine: Engine, monkeypatch, admin_open
):
    monkeypatch.setenv("MAX_CONTRACT_SNAPSHOT_BYTES_PER_DAY", "50")
    _use_memory_redis(monkeypatch)
    Session_ = sessionmaker(bind=engine, expire_on_commit=False)
    with Session_() as session:
        endpoints.admin_set_contract_storage_limit(
            session, address=CONTRACT, daily_bytes_limit=100, description="first"
        )
        endpoints.admin_set_contract_storage_limit(
            session, address=CONTRACT, daily_bytes_limit=200
        )
        session.commit()
        rows = endpoints.admin_list_contract_storage_limits(session)
        assert len(rows) == 1
        assert rows[0]["address"] == CONTRACT
        assert rows[0]["daily_bytes_limit"] == 200
        assert rows[0]["description"] == "first"

        quota = endpoints.admin_get_contract_storage_quota(session, address=CONTRACT)
        assert quota["global_daily_bytes_limit"] == 50
        assert quota["has_override"] is True
        assert quota["effective_daily_bytes_limit"] == 200
        assert quota["used_today_bytes"] == 0


@pytest.mark.parametrize("bad", [0, -1, "10", 1.5, True])
def test_admin_set_rejects_invalid_limits(engine: Engine, admin_open, bad):
    Session_ = sessionmaker(bind=engine, expire_on_commit=False)
    with Session_() as session:
        with pytest.raises(Exception) as exc_info:
            endpoints.admin_set_contract_storage_limit(
                session, address=CONTRACT, daily_bytes_limit=bad
            )
        assert getattr(exc_info.value, "code", None) == -32602


def test_admin_set_rejects_invalid_address(engine: Engine, admin_open):
    from backend.errors.errors import InvalidAddressError

    Session_ = sessionmaker(bind=engine, expire_on_commit=False)
    with Session_() as session:
        with pytest.raises(InvalidAddressError):
            endpoints.admin_set_contract_storage_limit(
                session, address="not-an-address", daily_bytes_limit=10
            )


def test_admin_requires_key_when_configured(engine: Engine, monkeypatch):
    monkeypatch.setenv("ADMIN_API_KEY", "secret")
    Session_ = sessionmaker(bind=engine, expire_on_commit=False)
    with Session_() as session:
        with pytest.raises(Exception) as exc_info:
            endpoints.admin_set_contract_storage_limit(
                session, address=CONTRACT, daily_bytes_limit=10, admin_key="wrong"
            )
        assert getattr(exc_info.value, "code", None) == -32000
        endpoints.admin_set_contract_storage_limit(
            session, address=CONTRACT, daily_bytes_limit=10, admin_key="secret"
        )
