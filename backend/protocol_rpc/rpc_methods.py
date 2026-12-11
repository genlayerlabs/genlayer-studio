"""RPC endpoint registrations using FastAPI dependency injection."""

from __future__ import annotations

from fastapi import Depends
from sqlalchemy.orm import Session

from backend.database_handler.accounts_manager import AccountsManager
from backend.database_handler.transactions_processor import TransactionsProcessor
from backend.protocol_rpc import endpoints as impl
from backend.protocol_rpc.dependencies import (
    get_accounts_manager,
    get_consensus,
    get_consensus_service,
    get_db_session,
    get_llm_provider_registry,
    get_message_handler,
    get_rate_limiter,
    get_api_key_id,
    get_snapshot_manager,
    get_sqlalchemy_db,
    get_transactions_parser,
    get_transactions_processor,
    get_validators_manager,
    get_genvm_manager,
    get_validators_registry,
)
from backend.protocol_rpc.rpc_decorators import rpc
from backend.protocol_rpc.rpc_endpoint_manager import LogPolicy

# ---------------------------------------------------------------------------
# Simulator endpoints
# ---------------------------------------------------------------------------


@rpc.method("ping", log_policy=LogPolicy.debug())
def ping() -> str:
    return impl.ping()


@rpc.method(name="sim_clearDbTables", description="Clear all tables in the database")
def clear_db_tables(
    tables: list,
    session: Session = Depends(get_db_session),
) -> None:
    return impl.clear_db_tables(session=session, tables=tables)


@rpc.method("sim_fundAccount")
def fund_account(
    account_address: str,
    amount: int | str,
    session: Session = Depends(get_db_session),
) -> str:
    return impl.fund_account(
        session=session, account_address=account_address, amount=amount
    )


@rpc.method("sim_getProvidersAndModels")
async def get_providers_and_models(
    llm_provider_registry=Depends(get_llm_provider_registry),
) -> list[dict]:
    return await impl.get_providers_and_models(
        llm_provider_registry=llm_provider_registry,
    )


@rpc.method("sim_resetDefaultsLlmProviders")
def reset_defaults_llm_providers(
    llm_provider_registry=Depends(get_llm_provider_registry),
) -> None:
    return impl.reset_defaults_llm_providers(
        llm_provider_registry=llm_provider_registry
    )


@rpc.method("sim_addProvider")
def add_provider(
    params: dict,
    session: Session = Depends(get_db_session),
) -> int:
    return impl.add_provider(session=session, params=params)


@rpc.method("sim_updateProvider")
def update_provider(
    id: int,
    params: dict,
    session: Session = Depends(get_db_session),
) -> None:
    return impl.update_provider(session=session, id=id, params=params)


@rpc.method("sim_deleteProvider")
def delete_provider(
    id: int,
    session: Session = Depends(get_db_session),
) -> None:
    return impl.delete_provider(session=session, id=id)


@rpc.method("sim_createValidator")
async def create_validator(
    stake: int,
    provider: str,
    model: str,
    config: dict | None = None,
    plugin: str | None = None,
    plugin_config: dict | None = None,
    session: Session = Depends(get_db_session),
    validators_manager=Depends(get_validators_manager),
    genvm_manager=Depends(get_genvm_manager),
) -> dict:
    return await impl.create_validator(
        session=session,
        validators_manager=validators_manager,
        genvm_manager=genvm_manager,
        stake=stake,
        provider=provider,
        model=model,
        config=config,
        plugin=plugin,
        plugin_config=plugin_config,
    )


@rpc.method("sim_replaceValidators")
async def replace_validators(
    validator_configs: list[dict],
    session: Session = Depends(get_db_session),
    validators_manager=Depends(get_validators_manager),
) -> list[dict]:
    return await impl.replace_validators(
        session=session,
        validators_manager=validators_manager,
        validator_configs=validator_configs,
    )


@rpc.method("sim_createRandomValidator")
async def create_random_validator(
    stake: int,
    session: Session = Depends(get_db_session),
    validators_manager=Depends(get_validators_manager),
    genvm_manager=Depends(get_genvm_manager),
) -> dict:
    return await impl.create_random_validator(
        session=session,
        validators_manager=validators_manager,
        genvm_manager=genvm_manager,
        stake=stake,
    )


@rpc.method("sim_createRandomValidators")
async def create_random_validators(
    count: int,
    min_stake: int,
    max_stake: int,
    limit_providers: list[str] | None = None,
    limit_models: list[str] | None = None,
    session: Session = Depends(get_db_session),
    validators_manager=Depends(get_validators_manager),
    genvm_manager=Depends(get_genvm_manager),
) -> list[dict]:
    return await impl.create_random_validators(
        session=session,
        validators_manager=validators_manager,
        genvm_manager=genvm_manager,
        count=count,
        min_stake=min_stake,
        max_stake=max_stake,
        limit_providers=limit_providers,
        limit_models=limit_models,
    )


@rpc.method("sim_updateValidator")
async def update_validator(
    validator_address: str,
    stake: int | None = None,
    provider: str | None = None,
    model: str | None = None,
    config: dict | None = None,
    plugin: str | None = None,
    plugin_config: dict | None = None,
    session: Session = Depends(get_db_session),
    validators_manager=Depends(get_validators_manager),
    genvm_manager=Depends(get_genvm_manager),
) -> dict:
    return await impl.update_validator(
        session=session,
        validators_manager=validators_manager,
        genvm_manager=genvm_manager,
        validator_address=validator_address,
        stake=stake,
        provider=provider,
        model=model,
        config=config,
        plugin=plugin,
        plugin_config=plugin_config,
    )


@rpc.method("sim_deleteValidator")
async def delete_validator(
    validator_address: str,
    validators_manager=Depends(get_validators_manager),
) -> str:
    return await impl.delete_validator(
        validators_manager=validators_manager,
        validator_address=validator_address,
    )


@rpc.method("sim_deleteAllValidators")
async def delete_all_validators(
    validators_manager=Depends(get_validators_manager),
) -> list[dict]:
    return await impl.delete_all_validators(validators_manager=validators_manager)


# The registry's shared long-lived session belongs to the loop: keep these async.
@rpc.method("sim_getAllValidators")
async def get_all_validators(
    validators_registry=Depends(get_validators_registry),
) -> list:
    return impl.get_all_validators(validators_registry=validators_registry)


@rpc.method("sim_getValidator")
async def get_validator(
    validator_address: str,
    validators_registry=Depends(get_validators_registry),
) -> dict:
    return impl.get_validator(
        validators_registry=validators_registry,
        validator_address=validator_address,
    )


@rpc.method("sim_countValidators")
async def count_validators(
    validators_registry=Depends(get_validators_registry),
) -> int:
    return impl.count_validators(validators_registry=validators_registry)


@rpc.method("sim_upgradeContractCode")
def upgrade_contract_code(
    contract_address: str,
    new_code: str,
    signature: str = None,
    admin_key: str = None,
    session: Session = Depends(get_db_session),
) -> dict:
    return impl.admin_upgrade_contract_code(
        session=session,
        contract_address=contract_address,
        new_code=new_code,
        signature=signature,
        admin_key=admin_key,
    )


@rpc.method("sim_cancelTransaction")
def cancel_transaction(
    transaction_hash: str,
    signature: str = None,
    admin_key: str = None,
    session: Session = Depends(get_db_session),
    msg_handler=Depends(get_message_handler),
) -> dict:
    return impl.cancel_transaction(
        session=session,
        transaction_hash=transaction_hash,
        msg_handler=msg_handler,
        signature=signature,
        admin_key=admin_key,
    )


@rpc.method("sim_getTransactionsForAddress", log_policy=LogPolicy.debug())
def get_transactions_for_address(
    address: str,
    transactions_processor: TransactionsProcessor = Depends(get_transactions_processor),
    accounts_manager: AccountsManager = Depends(get_accounts_manager),
) -> list[dict]:
    return impl.get_transactions_for_address(
        transactions_processor=transactions_processor,
        accounts_manager=accounts_manager,
        address=address,
    )


@rpc.method("sim_getSentTransactions", log_policy=LogPolicy.debug())
def get_sent_transactions(
    address: str,
    limit: int = 20,
    before_created_at: str | None = None,
    before_hash: str | None = None,
    transactions_processor: TransactionsProcessor = Depends(get_transactions_processor),
    accounts_manager: AccountsManager = Depends(get_accounts_manager),
) -> list[dict]:
    return impl.get_sent_transactions_summary(
        transactions_processor=transactions_processor,
        accounts_manager=accounts_manager,
        address=address,
        limit=limit,
        before_created_at=before_created_at,
        before_hash=before_hash,
    )


@rpc.method("sim_setFinalityWindowTime", log_policy=LogPolicy.debug())
def set_finality_window_time(
    seconds: int,
    consensus=Depends(get_consensus),
) -> dict:
    return impl.set_finality_window_time(consensus, seconds)


@rpc.method("sim_getFinalityWindowTime", log_policy=LogPolicy.debug())
def get_finality_window_time(
    consensus=Depends(get_consensus),
) -> dict:
    return impl.get_finality_window_time(consensus)


@rpc.method("sim_getFeeConfig", log_policy=LogPolicy.debug())
def get_fee_config() -> dict:
    return impl.get_studio_fee_config()


@rpc.method("sim_calculateRoundFees", log_policy=LogPolicy.debug())
def sim_calculate_round_fees(
    fees_distribution: dict,
    num_of_validators: int = 5,
    round: int = 0,
) -> str:
    return impl.sim_calculate_round_fees(
        fees_distribution,
        num_of_validators,
        round,
    )


@rpc.method("sim_minMessagePrimaryFees", log_policy=LogPolicy.debug())
def sim_min_message_primary_fees(fee_params: str) -> str:
    return impl.sim_min_message_primary_fees(fee_params)


@rpc.method("sim_estimateProposeReceiptGas", log_policy=LogPolicy.debug())
def sim_estimate_propose_receipt_gas(eq_outputs_length: int = 0) -> dict[str, str]:
    return impl.sim_estimate_propose_receipt_gas(eq_outputs_length)


@rpc.method("sim_estimateMessageRevealGas", log_policy=LogPolicy.debug())
def sim_estimate_message_reveal_gas(
    message_bytes: int,
    message_count: int,
) -> dict[str, str]:
    return impl.sim_estimate_message_reveal_gas(message_bytes, message_count)


@rpc.method("sim_getConsensusContract", log_policy=LogPolicy.debug())
def get_consensus_contract(
    contract_name: str,
    consensus_service=Depends(get_consensus_service),
) -> dict:
    """Deprecated: consensus contract info is now provided by genlayer-js chain config."""
    return impl.get_contract(consensus_service, contract_name)


@rpc.method("sim_createSnapshot")
def create_snapshot(
    snapshot_manager=Depends(get_snapshot_manager),
) -> int:
    return impl.create_snapshot(snapshot_manager=snapshot_manager)


@rpc.method("sim_restoreSnapshot")
def restore_snapshot(
    snapshot_id: int,
    snapshot_manager=Depends(get_snapshot_manager),
) -> bool:
    return impl.restore_snapshot(
        snapshot_manager=snapshot_manager, snapshot_id=snapshot_id
    )


@rpc.method("sim_deleteAllSnapshots")
def delete_all_snapshots(
    snapshot_manager=Depends(get_snapshot_manager),
) -> dict:
    return impl.delete_all_snapshots(snapshot_manager=snapshot_manager)


@rpc.method("sim_lintContract", log_policy=LogPolicy.debug())
def lint_contract(
    source_code: str,
    filename: str = "contract.py",
) -> dict:
    return impl.sim_lint_contract(source_code=source_code, filename=filename)


# ---------------------------------------------------------------------------
# GenLayer endpoints
# ---------------------------------------------------------------------------


@rpc.method("gen_getContractSchema", log_policy=LogPolicy.debug())
async def get_contract_schema(
    contract_address: str,
    session: Session = Depends(get_db_session),
    msg_handler=Depends(get_message_handler),
    genvm_manager=Depends(get_genvm_manager),
) -> dict:
    return await impl.get_contract_schema(
        session=session,
        genvm_manager=genvm_manager,
        msg_handler=msg_handler,
        contract_address=contract_address,
    )


@rpc.method("gen_getContractSchemaForCode", log_policy=LogPolicy.debug())
async def get_contract_schema_for_code(
    contract_code_hex: str,
    msg_handler=Depends(get_message_handler),
    genvm_manager=Depends(get_genvm_manager),
) -> dict:
    return await impl.get_contract_schema_for_code(
        genvm_manager=genvm_manager,
        msg_handler=msg_handler,
        contract_code_hex=contract_code_hex,
    )


@rpc.method("gen_getContractCode", log_policy=LogPolicy.debug())
def get_contract_code(
    contract_address: str,
    session: Session = Depends(get_db_session),
) -> dict:
    return impl.get_contract_code(session=session, contract_address=contract_address)


@rpc.method("gen_getContractNonce", log_policy=LogPolicy.debug())
def get_contract_nonce(
    contract_address: str,
    session: Session = Depends(get_db_session),
) -> int:
    """Get contract nonce (tx count TO contract) for upgrade signatures."""
    return impl.get_contract_nonce(session=session, contract_address=contract_address)


@rpc.method("gen_call")
async def gen_call(
    params: dict,
    session: Session = Depends(get_db_session),
    accounts_manager: AccountsManager = Depends(get_accounts_manager),
    msg_handler=Depends(get_message_handler),
    transactions_parser=Depends(get_transactions_parser),
    validators_manager=Depends(get_validators_manager),
    genvm_manager=Depends(get_genvm_manager),
) -> str:
    return await impl.gen_call(
        session=session,
        accounts_manager=accounts_manager,
        msg_handler=msg_handler,
        transactions_parser=transactions_parser,
        validators_manager=validators_manager,
        genvm_manager=genvm_manager,
        params=params,
    )


@rpc.method("sim_call")
async def sim_call(
    params: dict,
    session: Session = Depends(get_db_session),
    accounts_manager: AccountsManager = Depends(get_accounts_manager),
    msg_handler=Depends(get_message_handler),
    transactions_parser=Depends(get_transactions_parser),
    validators_manager=Depends(get_validators_manager),
    genvm_manager=Depends(get_genvm_manager),
) -> dict:
    return await impl.sim_call(
        session=session,
        accounts_manager=accounts_manager,
        msg_handler=msg_handler,
        transactions_parser=transactions_parser,
        validators_manager=validators_manager,
        genvm_manager=genvm_manager,
        params=params,
    )


@rpc.method("sim_estimateTransactionFees")
async def sim_estimate_transaction_fees(
    params: dict,
    session: Session = Depends(get_db_session),
    accounts_manager: AccountsManager = Depends(get_accounts_manager),
    msg_handler=Depends(get_message_handler),
    transactions_parser=Depends(get_transactions_parser),
    validators_manager=Depends(get_validators_manager),
    genvm_manager=Depends(get_genvm_manager),
) -> dict:
    return await impl.sim_estimate_transaction_fees(
        session=session,
        accounts_manager=accounts_manager,
        msg_handler=msg_handler,
        transactions_parser=transactions_parser,
        validators_manager=validators_manager,
        genvm_manager=genvm_manager,
        params=params,
    )


# ---------------------------------------------------------------------------
# Ethereum-compatible endpoints
# ---------------------------------------------------------------------------


@rpc.method("eth_getBalance", log_policy=LogPolicy.debug())
def eth_get_balance(
    account_address: str,
    accounts_manager: AccountsManager = Depends(get_accounts_manager),
    block_tag: str = "latest",
) -> int:
    return impl.get_balance(
        accounts_manager=accounts_manager,
        account_address=account_address,
        block_tag=block_tag,
    )


@rpc.method("eth_getTransactionByHash", log_policy=LogPolicy.debug())
def eth_get_transaction_by_hash(
    transaction_hash: str,
    transactions_processor: TransactionsProcessor = Depends(get_transactions_processor),
    sim_config: dict | None = None,
) -> dict:
    return impl.get_transaction_by_hash(
        transactions_processor=transactions_processor,
        transaction_hash=transaction_hash,
        sim_config=sim_config,
    )


@rpc.method("gen_getStudioTransactionByHash")
def get_studio_transaction_by_hash(
    transaction_hash: str,
    full: bool = True,
    transactions_processor: TransactionsProcessor = Depends(get_transactions_processor),
) -> dict:
    return impl.get_studio_transaction_by_hash(
        transactions_processor=transactions_processor,
        transaction_hash=transaction_hash,
        full=full,
    )


@rpc.method("gen_getTransactionStatus", log_policy=LogPolicy.debug())
def get_transaction_status(
    transaction_hash: str | dict,
    transactions_processor: TransactionsProcessor = Depends(get_transactions_processor),
) -> str | dict:
    return impl.get_transaction_status(
        transactions_processor=transactions_processor,
        transaction_hash=transaction_hash,
    )


@rpc.method("gen_getTransactionStatusDetails", log_policy=LogPolicy.debug())
def get_transaction_status_details(
    transaction_hash: str,
    transactions_processor: TransactionsProcessor = Depends(get_transactions_processor),
) -> dict:
    return impl.get_transaction_status_details(
        transactions_processor=transactions_processor,
        transaction_hash=transaction_hash,
    )


@rpc.method("gen_getTransactionLifecycle", log_policy=LogPolicy.debug())
def get_transaction_lifecycle(
    params: dict,
    transactions_processor: TransactionsProcessor = Depends(get_transactions_processor),
) -> dict:
    return impl.get_transaction_lifecycle(
        transactions_processor=transactions_processor,
        params=params,
    )


@rpc.method("gen_estimateLatestAppealCharge", log_policy=LogPolicy.debug())
def estimate_latest_appeal_charge(
    params: dict,
    transactions_processor: TransactionsProcessor = Depends(get_transactions_processor),
) -> dict:
    return impl.estimate_latest_appeal_charge(
        transactions_processor=transactions_processor,
        params=params,
    )


@rpc.method("eth_call", log_policy=LogPolicy.debug())
async def eth_call(
    params: dict,
    session: Session = Depends(get_db_session),
    accounts_manager: AccountsManager = Depends(get_accounts_manager),
    msg_handler=Depends(get_message_handler),
    transactions_parser=Depends(get_transactions_parser),
    validators_manager=Depends(get_validators_manager),
    genvm_manager=Depends(get_genvm_manager),
    transactions_processor: TransactionsProcessor = Depends(get_transactions_processor),
    block_tag: str = "latest",
) -> str:
    return await impl.eth_call(
        session=session,
        accounts_manager=accounts_manager,
        msg_handler=msg_handler,
        transactions_parser=transactions_parser,
        validators_manager=validators_manager,
        genvm_manager=genvm_manager,
        transactions_processor=transactions_processor,
        params=params,
        block_tag=block_tag,
    )


@rpc.method("eth_sendRawTransaction")
def eth_send_raw_transaction(
    signed_rollup_transaction: str,
    session: Session = Depends(get_db_session),
    msg_handler=Depends(get_message_handler),
    transactions_parser=Depends(get_transactions_parser),
    consensus_service=Depends(get_consensus_service),
    sim_config: dict | None = None,
    api_key_id: int | None = Depends(get_api_key_id),
) -> str:
    return impl.send_raw_transaction(
        session=session,
        msg_handler=msg_handler,
        transactions_parser=transactions_parser,
        consensus_service=consensus_service,
        signed_rollup_transaction=signed_rollup_transaction,
        sim_config=sim_config,
        api_key_id=api_key_id,
    )


@rpc.method("eth_getTransactionCount", log_policy=LogPolicy.debug())
def eth_get_transaction_count(
    address: str,
    transactions_processor: TransactionsProcessor = Depends(get_transactions_processor),
    block: str = "latest",
) -> str:
    return impl.get_transaction_count(
        transactions_processor=transactions_processor,
        address=address,
        block=block,
    )


@rpc.method("eth_chainId", log_policy=LogPolicy.debug())
def eth_chain_id() -> str:
    return impl.get_chain_id()


@rpc.method("net_version", log_policy=LogPolicy.debug())
def net_version() -> str:
    return impl.get_net_version()


@rpc.method("eth_blockNumber", log_policy=LogPolicy.debug())
def eth_block_number(
    transactions_processor: TransactionsProcessor = Depends(get_transactions_processor),
) -> str:
    return impl.get_block_number(transactions_processor)


@rpc.method("eth_getBlockByNumber", log_policy=LogPolicy.debug())
def eth_get_block_by_number(
    block_number: str,
    full_transactions: bool,
    transactions_processor: TransactionsProcessor = Depends(get_transactions_processor),
) -> dict:
    return impl.get_block_by_number(
        transactions_processor=transactions_processor,
        block_number=block_number,
        full_tx=full_transactions,
    )


@rpc.method("eth_gasPrice", log_policy=LogPolicy.debug())
def eth_gas_price() -> str:
    return impl.get_gas_price()


@rpc.method("eth_estimateGas", log_policy=LogPolicy.debug())
def eth_estimate_gas(
    transaction: dict,
) -> str:
    return impl.get_gas_estimate(transaction)


@rpc.method("eth_getTransactionReceipt", log_policy=LogPolicy.debug())
def eth_get_transaction_receipt(
    transaction_hash: str,
    transactions_processor: TransactionsProcessor = Depends(get_transactions_processor),
) -> dict | None:
    return impl.get_transaction_receipt(
        transactions_processor=transactions_processor,
        transaction_hash=transaction_hash,
    )


@rpc.method("eth_getBlockByHash", log_policy=LogPolicy.debug())
def eth_get_block_by_hash(
    block_hash: str,
    full_transactions: bool,
    transactions_processor: TransactionsProcessor = Depends(get_transactions_processor),
) -> dict | None:
    return impl.get_block_by_hash(
        transactions_processor=transactions_processor,
        block_hash=block_hash,
        full_tx=full_transactions,
    )


@rpc.method("eth_feeHistory", log_policy=LogPolicy.debug())
def eth_fee_history(
    block_count: int,
    newest_block: str = "latest",
    reward_percentiles: list | None = None,
) -> dict:
    """Return empty fee history — Studio transactions are gasless."""
    return {
        "baseFeePerGas": ["0x0", "0x0"],
        "gasUsedRatio": [0.0],
        "oldestBlock": "0x0",
    }


@rpc.method("eth_maxPriorityFeePerGas", log_policy=LogPolicy.debug())
def eth_max_priority_fee_per_gas() -> str:
    """Studio transactions are gasless."""
    return "0x0"


@rpc.method("eth_syncing", log_policy=LogPolicy.debug())
def eth_syncing() -> bool:
    """Studio is never syncing."""
    return False


@rpc.method("eth_getLogs", log_policy=LogPolicy.debug())
def eth_get_logs(filter: dict) -> list:
    """Return empty logs — Studio doesn't index EVM logs."""
    return []


@rpc.method("eth_getCode", log_policy=LogPolicy.debug())
def eth_get_code(address: str, block: str = "latest") -> str:
    """Return empty code for all addresses — Studio contracts aren't EVM bytecode."""
    return "0x"


@rpc.method("sim_updateTransactionStatus")
def sim_update_transaction_status(
    transaction_hash: str,
    new_status: str,
    session: Session = Depends(get_db_session),
) -> dict:
    return impl.update_transaction_status(
        session=session,
        transaction_hash=transaction_hash,
        new_status=new_status,
    )


# ---------------------------------------------------------------------------
# Developer endpoints
# ---------------------------------------------------------------------------


@rpc.method("dev_getPoolStatus")
def dev_get_pool_status(
    sqlalchemy_db=Depends(get_sqlalchemy_db),
) -> dict:
    return impl.dev_get_pool_status(sqlalchemy_db)


# ---------------------------------------------------------------------------
# Admin API key rate limiting endpoints
# ---------------------------------------------------------------------------


@rpc.method("admin_setContractStorageLimit", log_policy=LogPolicy.sensitive())
def rpc_admin_set_contract_storage_limit(
    address: str,
    daily_bytes_limit: int | None = None,
    description: str = None,
    admin_key: str = None,
    session: Session = Depends(get_db_session),
) -> dict:
    return impl.admin_set_contract_storage_limit(
        session=session,
        address=address,
        daily_bytes_limit=daily_bytes_limit,
        description=description,
        admin_key=admin_key,
    )


@rpc.method("admin_removeContractStorageLimit", log_policy=LogPolicy.sensitive())
def rpc_admin_remove_contract_storage_limit(
    address: str,
    admin_key: str = None,
    session: Session = Depends(get_db_session),
) -> dict:
    return impl.admin_remove_contract_storage_limit(
        session=session, address=address, admin_key=admin_key
    )


@rpc.method("admin_listContractStorageLimits", log_policy=LogPolicy.sensitive())
def rpc_admin_list_contract_storage_limits(
    admin_key: str = None,
    session: Session = Depends(get_db_session),
) -> list[dict]:
    return impl.admin_list_contract_storage_limits(session=session, admin_key=admin_key)


@rpc.method("admin_getContractStorageQuota", log_policy=LogPolicy.sensitive())
def rpc_admin_get_contract_storage_quota(
    address: str,
    admin_key: str = None,
    session: Session = Depends(get_db_session),
) -> dict:
    return impl.admin_get_contract_storage_quota(
        session=session, address=address, admin_key=admin_key
    )


@rpc.method("admin_createTier", log_policy=LogPolicy.sensitive())
def rpc_admin_create_tier(
    name: str,
    rate_limit_minute: int,
    rate_limit_hour: int,
    rate_limit_day: int,
    admin_key: str = None,
    session: Session = Depends(get_db_session),
) -> dict:
    return impl.admin_create_tier(
        session=session,
        name=name,
        rate_limit_minute=rate_limit_minute,
        rate_limit_hour=rate_limit_hour,
        rate_limit_day=rate_limit_day,
        admin_key=admin_key,
    )


@rpc.method("admin_listTiers", log_policy=LogPolicy.sensitive())
def rpc_admin_list_tiers(
    admin_key: str = None,
    session: Session = Depends(get_db_session),
) -> list[dict]:
    return impl.admin_list_tiers(session=session, admin_key=admin_key)


@rpc.method("admin_createApiKey", log_policy=LogPolicy.sensitive())
def rpc_admin_create_api_key(
    tier_name: str,
    description: str = None,
    admin_key: str = None,
    session: Session = Depends(get_db_session),
) -> dict:
    return impl.admin_create_api_key(
        session=session,
        tier_name=tier_name,
        description=description,
        admin_key=admin_key,
    )


@rpc.method("admin_deactivateApiKey", log_policy=LogPolicy.sensitive())
async def rpc_admin_deactivate_api_key(
    key_prefix: str,
    admin_key: str = None,
    session: Session = Depends(get_db_session),
    rate_limiter=Depends(get_rate_limiter),
) -> dict:
    return await impl.admin_deactivate_api_key(
        session=session,
        key_prefix=key_prefix,
        rate_limiter=rate_limiter,
        admin_key=admin_key,
    )


@rpc.method("admin_getApiKeyUsage", log_policy=LogPolicy.sensitive())
def rpc_admin_get_api_key_usage(
    key_prefix: str = None,
    api_key_id: int = None,
    from_timestamp: str | int | None = None,
    to_timestamp: str | int | None = None,
    admin_key: str = None,
    session: Session = Depends(get_db_session),
) -> dict:
    return impl.admin_get_api_key_usage(
        session=session,
        key_prefix=key_prefix,
        api_key_id=api_key_id,
        from_timestamp=from_timestamp,
        to_timestamp=to_timestamp,
        admin_key=admin_key,
    )


@rpc.method("admin_getApiKeyTransactions", log_policy=LogPolicy.sensitive())
def rpc_admin_get_api_key_transactions(
    key_prefix: str = None,
    api_key_id: int = None,
    from_timestamp: str | int | None = None,
    to_timestamp: str | int | None = None,
    limit: int = 50,
    offset: int = 0,
    admin_key: str = None,
    session: Session = Depends(get_db_session),
) -> dict:
    return impl.admin_get_api_key_transactions(
        session=session,
        key_prefix=key_prefix,
        api_key_id=api_key_id,
        from_timestamp=from_timestamp,
        to_timestamp=to_timestamp,
        limit=limit,
        offset=offset,
        admin_key=admin_key,
    )
