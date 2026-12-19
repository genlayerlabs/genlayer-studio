---
name: manage-contract-storage-limits
description: Raise, lower, remove, and inspect per-contract exceptions to the daily snapshot storage quota (MAX_CONTRACT_SNAPSHOT_BYTES_PER_DAY)
invocation: user
---

# Manage Contract Storage Limits

Hosted Studios cap the contract snapshot bytes each contract can add per UTC day with the global env var `MAX_CONTRACT_SNAPSHOT_BYTES_PER_DAY`. A write to a contract over its budget is rejected with `-32031 "... exceeded the daily snapshot storage budget ..."`.

These admin methods give single contracts their own budget, so the global value can stay low:

- A higher limit for a contract that needs more (a popular app).
- A lower limit for a contract that is abusing the sandbox.
- `null` for no limit at all.

Overrides are stored in the `contract_storage_quota_overrides` table and are read on every write, so a change takes effect on the next transaction, with no restart. They only apply while `MAX_CONTRACT_SNAPSHOT_BYTES_PER_DAY` is set; with it unset, no contract is limited.

## Setup

1. **Ask the user** which environment they are targeting:
   - **Local dev**: `BASE_URL=http://localhost:4000/api`, no `admin_key` needed
   - **Hosted** (dev/stg/prd): `BASE_URL=https://<domain>/api`, requires `admin_key`
2. For hosted deployments, **ask the user for the `ADMIN_API_KEY`** (stored in k8s secrets as `ADMIN_API_KEY`).

Always use `--data-binary @-` with a quoted heredoc so the admin key is not shell-expanded.

## Operations

### Inspect a contract

Shows the global limit, the override, the limit in force, the bytes charged today, and the current live state size (the cost of each write).

```bash
curl -s -X POST "$BASE_URL" -H "Content-Type: application/json" --data-binary @- <<'EOF' | python3 -m json.tool
{"jsonrpc":"2.0","method":"admin_getContractStorageQuota","params":{"address":"<CONTRACT_ADDRESS>","admin_key":"<ADMIN_KEY>"},"id":1}
EOF
```

### Set or change a contract's limit

`daily_bytes_limit` is in bytes (10 GiB = `10737418240`). Pass `null` to exempt the contract. Calling it again for the same address replaces the limit; `description` is kept unless a new one is passed.

```bash
curl -s -X POST "$BASE_URL" -H "Content-Type: application/json" --data-binary @- <<'EOF' | python3 -m json.tool
{"jsonrpc":"2.0","method":"admin_setContractStorageLimit","params":{"address":"<CONTRACT_ADDRESS>","daily_bytes_limit":10737418240,"description":"<WHO / WHY>","admin_key":"<ADMIN_KEY>"},"id":1}
EOF
```

Bytes already charged today still count: raising the limit lets the contract write again right away, lowering it below today's usage blocks it until the next UTC day.

### List overrides

```bash
curl -s -X POST "$BASE_URL" -H "Content-Type: application/json" --data-binary @- <<'EOF' | python3 -m json.tool
{"jsonrpc":"2.0","method":"admin_listContractStorageLimits","params":{"admin_key":"<ADMIN_KEY>"},"id":1}
EOF
```

### Remove an override

The contract goes back to the global limit.

```bash
curl -s -X POST "$BASE_URL" -H "Content-Type: application/json" --data-binary @- <<'EOF' | python3 -m json.tool
{"jsonrpc":"2.0","method":"admin_removeContractStorageLimit","params":{"address":"<CONTRACT_ADDRESS>","admin_key":"<ADMIN_KEY>"},"id":1}
EOF
```

## Common Errors

| Error | Cause |
|-------|-------|
| `-32000` "Invalid or missing admin key" | Missing or wrong `admin_key` |
| `-32602` "daily_bytes_limit must be a positive integer or null" | `0`, a negative number, a string or a float was passed |
| Invalid address error | `address` is not a 20-byte hex address |
| `-32001` "No storage limit override for contract X" | Remove called for a contract without an override |

## Reference

- Quota logic: `backend/protocol_rpc/contract_storage_quota.py`
- Endpoints: `backend/protocol_rpc/endpoints.py` (`admin_*_contract_storage_*`)
- Model: `backend/database_handler/models.py` (`ContractStorageQuotaOverride`)
