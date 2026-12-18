from typing import List, Optional

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Enum,
    Integer,
    Index,
    PrimaryKeyConstraint,
    String,
    TypeDecorator,
    UniqueConstraint,
    func,
    text,
    ForeignKey,
    LargeBinary,
    Numeric,
    Sequence,
)
from sqlalchemy.dialects.postgresql import JSONB


class IntNumeric(TypeDecorator):
    """Numeric column that returns Python int instead of Decimal."""

    impl = Numeric
    cache_ok = True

    def __init__(self):
        super().__init__(precision=78, scale=0)

    def process_result_value(self, value, dialect):
        if value is not None:
            return int(value)
        return value


from sqlalchemy.orm import (
    DeclarativeBase,
    Mapped,
    mapped_column,
    MappedAsDataclass,
    relationship,
)
import datetime
import enum


class TransactionStatus(enum.Enum):
    PENDING = "PENDING"
    ACTIVATED = "ACTIVATED"
    CANCELED = "CANCELED"
    PROPOSING = "PROPOSING"
    COMMITTING = "COMMITTING"
    REVEALING = "REVEALING"
    ACCEPTED = "ACCEPTED"
    FINALIZED = "FINALIZED"
    UNDETERMINED = "UNDETERMINED"
    LEADER_TIMEOUT = "LEADER_TIMEOUT"
    VALIDATORS_TIMEOUT = "VALIDATORS_TIMEOUT"


# We map them to `DataClass`es in order to have better type hints https://docs.sqlalchemy.org/en/20/orm/dataclasses.html#declarative-dataclass-mapping
class Base(MappedAsDataclass, DeclarativeBase):
    pass


class CurrentState(Base):
    __tablename__ = "current_state"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="current_state_pkey"),
        CheckConstraint("balance >= 0", name="check_balance_non_negative"),
    )

    id: Mapped[str] = mapped_column(String(255), primary_key=True)
    data: Mapped[dict] = mapped_column(JSONB)
    balance: Mapped[int] = mapped_column(IntNumeric(), default=0, nullable=False)
    # Executor version or `re:` selector this contract is pinned to, forwarded
    # to the GenVM manager as `reroute_to`. NULL means "no override, resolve
    # from the manifest".
    genvm_executor_selector: Mapped[Optional[str]] = mapped_column(
        String(255), default=None, nullable=True
    )
    updated_at: Mapped[Optional[datetime.datetime]] = mapped_column(
        DateTime(True),
        init=False,
        server_default=func.current_timestamp(),
        onupdate=func.current_timestamp(),
    )


transactions_queue_order_seq = Sequence("transactions_queue_order_seq")


class EvmEnvelope(Base):
    """Mined signed EVM envelopes, including execution reverts.

    Consensus relies on the execution-chain account nonce and transaction hash
    for replay protection. Studio records the same boundary explicitly because
    lifecycle calls do not create GenLayer ``transactions`` rows.
    """

    __tablename__ = "evm_envelopes"
    __table_args__ = (
        PrimaryKeyConstraint("hash", name="evm_envelopes_pkey"),
        UniqueConstraint(
            "from_address",
            "nonce",
            name="evm_envelopes_from_address_nonce_key",
        ),
        CheckConstraint("nonce >= 0", name="evm_envelopes_nonce_unsigned"),
    )

    hash: Mapped[str] = mapped_column(String(66), primary_key=True)
    from_address: Mapped[str] = mapped_column(String(255), nullable=False)
    nonce: Mapped[int] = mapped_column(IntNumeric(), nullable=False)
    result: Mapped[str] = mapped_column(String(66), nullable=False)
    to_address: Mapped[Optional[str]] = mapped_column(String(255), default=None)
    success: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False)
    error: Mapped[Optional[str]] = mapped_column(String(1024), default=None)
    created_at: Mapped[Optional[datetime.datetime]] = mapped_column(
        DateTime(True), server_default=func.current_timestamp(), init=False
    )


class Transactions(Base):
    __tablename__ = "transactions"
    __table_args__ = (
        CheckConstraint(
            "type = ANY (ARRAY[0, 1, 2, 3])", name="transactions_type_check"
        ),
        PrimaryKeyConstraint("hash", name="transactions_pkey"),
        CheckConstraint("value >= 0", name="value_unsigned_int"),
    )

    hash: Mapped[str] = mapped_column(String(66), primary_key=True, unique=True)
    status: Mapped[TransactionStatus] = mapped_column(
        Enum(
            TransactionStatus,
            name="transaction_status",
        ),
        server_default=text("'PENDING'::transaction_status"),
        nullable=False,
    )
    from_address: Mapped[Optional[str]] = mapped_column(String(255))
    to_address: Mapped[Optional[str]] = mapped_column(String(255))
    input_data: Mapped[Optional[dict]] = mapped_column(JSONB)
    data: Mapped[Optional[dict]] = mapped_column(JSONB)
    consensus_data: Mapped[Optional[dict]] = mapped_column(JSONB)
    nonce: Mapped[Optional[int]] = mapped_column(Integer)
    value: Mapped[Optional[int]] = mapped_column(IntNumeric())
    type: Mapped[Optional[int]] = mapped_column(Integer)
    gaslimit: Mapped[Optional[int]] = mapped_column(BigInteger)
    created_at: Mapped[Optional[datetime.datetime]] = mapped_column(
        DateTime(True), server_default=func.current_timestamp(), init=False
    )
    # Durable issuance order. Consensus queues are slot-ordered; timestamps are
    # only metadata and PostgreSQL CURRENT_TIMESTAMP is fixed at transaction
    # start, so it cannot safely order concurrent admissions.
    queue_order: Mapped[int] = mapped_column(
        BigInteger,
        transactions_queue_order_seq,
        server_default=transactions_queue_order_seq.next_value(),
        nullable=False,
        init=False,
    )
    leader_only: Mapped[bool] = mapped_column(Boolean)
    r: Mapped[Optional[int]] = mapped_column(Integer)
    s: Mapped[Optional[int]] = mapped_column(Integer)
    v: Mapped[Optional[int]] = mapped_column(Integer)
    appeal_failed: Mapped[Optional[int]] = mapped_column(Integer)
    consensus_history: Mapped[Optional[dict]] = mapped_column(JSONB)
    timestamp_appeal: Mapped[Optional[int]] = mapped_column(BigInteger)
    appeal_processing_time: Mapped[Optional[int]] = mapped_column(Integer)
    contract_snapshot: Mapped[Optional[dict]] = mapped_column(JSONB)
    config_rotation_rounds: Mapped[Optional[int]] = mapped_column(Integer)
    num_of_initial_validators: Mapped[Optional[int]] = mapped_column(Integer)
    last_vote_timestamp: Mapped[Optional[int]] = mapped_column(BigInteger)
    rotation_count: Mapped[Optional[int]] = mapped_column(Integer)
    leader_timeout_validators: Mapped[Optional[list]] = mapped_column(JSONB)
    sim_config: Mapped[Optional[dict]] = mapped_column(
        JSONB, nullable=True, default=None
    )
    triggered_on: Mapped[Optional[str]] = mapped_column(
        String(20), nullable=True, default=None
    )  # "accepted" or "finalized" - indicates when this triggered tx was created

    # Relationship for triggered transactions
    triggered_by_hash: Mapped[Optional[str]] = mapped_column(
        ForeignKey("transactions.hash", name="triggered_by_hash_fkey"),
        init=False,
    )

    triggered_by: Mapped[Optional["Transactions"]] = relationship(
        "Transactions",
        remote_side=[hash],
        foreign_keys=[triggered_by_hash],
        back_populates="triggered_transactions",
        default=None,
    )
    triggered_transactions: Mapped[List["Transactions"]] = relationship(
        "Transactions",
        back_populates="triggered_by",
        init=False,
    )
    appealed: Mapped[bool] = mapped_column(Boolean, default=False)
    appeal_undetermined: Mapped[bool] = mapped_column(Boolean, default=False)
    appeal_leader_timeout: Mapped[bool] = mapped_column(Boolean, default=False)
    appeal_validators_timeout: Mapped[bool] = mapped_column(Boolean, default=False)
    timestamp_awaiting_finalization: Mapped[Optional[int]] = mapped_column(
        BigInteger, default=None
    )
    blocked_at: Mapped[Optional[datetime.datetime]] = mapped_column(
        DateTime(True), nullable=True, default=None
    )
    worker_id: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True, default=None
    )
    origin_address: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True, default=None
    )
    execution_mode: Mapped[str] = mapped_column(
        String(30), server_default="NORMAL", nullable=False, default="NORMAL"
    )
    value_credited: Mapped[bool] = mapped_column(
        Boolean, server_default="false", nullable=False, default=False
    )
    recovery_count: Mapped[int] = mapped_column(
        Integer, server_default="0", nullable=False, default=0
    )
    # api_keys.id of the request that submitted this tx or its root ancestor.
    api_key_id: Mapped[Optional[int]] = mapped_column(
        Integer, nullable=True, default=None
    )


class TransactionSnapshotArchive(Base):
    __tablename__ = "transaction_snapshot_archives"
    __table_args__ = (
        CheckConstraint(
            "backend IN ('file', 'gcs', 's3')",
            name="transaction_snapshot_archives_backend_check",
        ),
        CheckConstraint(
            "archive_status IN ('archived', 'pruned')",
            name="transaction_snapshot_archives_status_check",
        ),
    )

    tx_hash: Mapped[str] = mapped_column(
        String(66),
        ForeignKey("transactions.hash", ondelete="CASCADE"),
        primary_key=True,
    )
    backend: Mapped[str] = mapped_column(String(20), nullable=False)
    object_key: Mapped[str] = mapped_column(String(1024), nullable=False)
    uri: Mapped[str] = mapped_column(String(2048), nullable=False)
    snapshot_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    compressed_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    snapshot_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    compressed_bytes: Mapped[int] = mapped_column(BigInteger, nullable=False)
    bucket: Mapped[Optional[str]] = mapped_column(String(255), default=None)
    format: Mapped[str] = mapped_column(
        String(64),
        nullable=False,
        server_default="full-json-gzip-v1",
        default="full-json-gzip-v1",
    )
    archive_status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        server_default="archived",
        default="archived",
    )
    archived_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(True),
        server_default=func.current_timestamp(),
        init=False,
    )
    pruned_at: Mapped[Optional[datetime.datetime]] = mapped_column(
        DateTime(True), nullable=True, default=None
    )
    verified_at: Mapped[Optional[datetime.datetime]] = mapped_column(
        DateTime(True), nullable=True, default=None
    )
    object_metadata: Mapped[Optional[dict]] = mapped_column(
        JSONB, nullable=True, default=None
    )


class Validators(Base):
    __tablename__ = "validators"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="validators_pkey"),
        CheckConstraint("stake >= 0", name="stake_unsigned_int"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, init=False)
    stake: Mapped[int] = mapped_column(Integer)
    config: Mapped[dict] = mapped_column(JSONB)
    address: Mapped[Optional[str]] = mapped_column(String(255))
    provider: Mapped[str] = mapped_column(String(255))
    model: Mapped[str] = mapped_column(String(255))
    plugin: Mapped[str] = mapped_column(String(255))
    plugin_config: Mapped[dict] = mapped_column(JSONB)
    created_at: Mapped[Optional[datetime.datetime]] = mapped_column(
        DateTime(True), server_default=func.current_timestamp(), init=False
    )
    private_key: Mapped[Optional[str]] = mapped_column(String(255))


class LLMProviderDBModel(Base):
    __tablename__ = "llm_provider"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="llm_provider_pkey"),
        UniqueConstraint(
            "provider", "model", "plugin", name="unique_provider_model_plugin"
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, init=False)
    provider: Mapped[str] = mapped_column(String(255))
    model: Mapped[str] = mapped_column(String(255))
    config: Mapped[dict | str] = mapped_column(JSONB)
    plugin: Mapped[str] = mapped_column(String(255), nullable=False)
    plugin_config: Mapped[dict] = mapped_column(JSONB)
    is_default: Mapped[bool] = mapped_column(Boolean, nullable=False)
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(True), server_default=func.current_timestamp(), init=False
    )
    updated_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(True),
        init=False,
        server_default=func.current_timestamp(),
        onupdate=func.current_timestamp(),
    )


class Snapshot(Base):
    __tablename__ = "snapshots"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="snapshots_pkey"),
        UniqueConstraint("snapshot_id", name="snapshots_snapshot_id_key"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, init=False)
    snapshot_id: Mapped[int] = mapped_column(
        Integer,
        Sequence("snapshot_id_seq", start=1, increment=1),
        unique=True,
        nullable=False,
        init=False,
    )  # Incremental identifier
    state_data: Mapped[bytes] = mapped_column(
        LargeBinary
    )  # Stores compressed state data as bytes
    transaction_data: Mapped[bytes] = mapped_column(
        LargeBinary
    )  # Stores compressed transaction data as bytes
    created_at: Mapped[datetime.datetime] = mapped_column(
        DateTime(True), server_default=func.current_timestamp(), init=False
    )


class ApiTier(Base):
    __tablename__ = "api_tiers"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="api_tiers_pkey"),
        UniqueConstraint("name", name="api_tiers_name_key"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, init=False)
    name: Mapped[str] = mapped_column(String(50), unique=True)
    rate_limit_minute: Mapped[int] = mapped_column(Integer)
    rate_limit_hour: Mapped[int] = mapped_column(Integer)
    rate_limit_day: Mapped[int] = mapped_column(Integer)
    created_at: Mapped[Optional[datetime.datetime]] = mapped_column(
        DateTime(True), server_default=func.current_timestamp(), init=False
    )


class ContractStorageQuotaOverride(Base):
    """Per-contract override of MAX_CONTRACT_SNAPSHOT_BYTES_PER_DAY.

    A row replaces the global daily snapshot-byte budget for one contract.
    ``daily_bytes_limit`` NULL means the contract is exempt from the quota.
    """

    __tablename__ = "contract_storage_quota_overrides"
    __table_args__ = (
        PrimaryKeyConstraint("address", name="contract_storage_quota_overrides_pkey"),
        CheckConstraint(
            "daily_bytes_limit IS NULL OR daily_bytes_limit > 0",
            name="check_daily_bytes_limit_positive",
        ),
    )

    address: Mapped[str] = mapped_column(String(255), primary_key=True)
    daily_bytes_limit: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    description: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True, default=None
    )
    created_at: Mapped[Optional[datetime.datetime]] = mapped_column(
        DateTime(True), server_default=func.current_timestamp(), init=False
    )
    updated_at: Mapped[Optional[datetime.datetime]] = mapped_column(
        DateTime(True),
        server_default=func.current_timestamp(),
        onupdate=func.current_timestamp(),
        init=False,
    )


class ApiKey(Base):
    __tablename__ = "api_keys"
    __table_args__ = (
        PrimaryKeyConstraint("id", name="api_keys_pkey"),
        UniqueConstraint("key_hash", name="api_keys_key_hash_key"),
        Index(
            "api_keys_long_prefix_unique",
            "key_prefix",
            unique=True,
            postgresql_where=text("length(key_prefix) > 8"),
        ),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, init=False)
    key_prefix: Mapped[str] = mapped_column(String(20))
    key_hash: Mapped[str] = mapped_column(String(64), unique=True)
    tier_id: Mapped[int] = mapped_column(Integer, ForeignKey("api_tiers.id"))
    is_active: Mapped[bool] = mapped_column(Boolean, default=True)
    description: Mapped[Optional[str]] = mapped_column(
        String(255), nullable=True, default=None
    )
    created_at: Mapped[Optional[datetime.datetime]] = mapped_column(
        DateTime(True), server_default=func.current_timestamp(), init=False
    )
    last_used_at: Mapped[Optional[datetime.datetime]] = mapped_column(
        DateTime(True), nullable=True, init=False
    )
