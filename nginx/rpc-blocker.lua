-- rpc-blocker.lua
local cjson = require "cjson"

if ngx.req.get_method() ~= "POST" then
    return
end

-- Default deny new methods on this public proxy.
local allowed = {
    ["eth_blockNumber"] = true,
    ["eth_call"] = true,
    ["eth_chainId"] = true,
    ["eth_estimateGas"] = true,
    ["eth_feeHistory"] = true,
    ["eth_gasPrice"] = true,
    ["eth_getBalance"] = true,
    ["eth_getBlockByHash"] = true,
    ["eth_getBlockByNumber"] = true,
    ["eth_getCode"] = true,
    ["eth_getLogs"] = true,
    ["eth_getTransactionByHash"] = true,
    ["eth_getTransactionCount"] = true,
    ["eth_getTransactionReceipt"] = true,
    ["eth_maxPriorityFeePerGas"] = true,
    ["eth_sendRawTransaction"] = true,
    ["eth_syncing"] = true,
    ["gen_call"] = true,
    ["gen_estimateLatestAppealCharge"] = true,
    ["gen_getContractCode"] = true,
    ["gen_getContractNonce"] = true,
    ["gen_getContractSchema"] = true,
    ["gen_getContractSchemaForCode"] = true,
    ["gen_getStudioTransactionByHash"] = true,
    ["gen_getTransactionLifecycle"] = true,
    ["gen_getTransactionStatus"] = true,
    ["gen_getTransactionStatusDetails"] = true,
    ["net_version"] = true,
    ["ping"] = true,
    ["sim_calculateRoundFees"] = true,
    ["sim_call"] = true,
    ["sim_cancelTransaction"] = true,
    ["sim_countValidators"] = true,
    ["sim_estimateMessageRevealGas"] = true,
    ["sim_estimateProposeReceiptGas"] = true,
    ["sim_estimateTransactionFees"] = true,
    ["sim_fundAccount"] = true,
    ["sim_getAllValidators"] = true,
    ["sim_getConsensusContract"] = true,
    ["sim_getFeeConfig"] = true,
    ["sim_getFinalityWindowTime"] = true,
    ["sim_getProvidersAndModels"] = true,
    ["sim_getTransactionsForAddress"] = true,
    ["sim_getValidator"] = true,
    ["sim_lintContract"] = true,
    ["sim_minMessagePrimaryFees"] = true,
    ["sim_upgradeContractCode"] = true,
}

-- Main function to handle the filtering
local function filter_rpc_methods()
    ngx.req.read_body()
    local body = ngx.req.get_body_data()

    if not body then
        ngx.status = 400
        ngx.say(cjson.encode({
            error = {
                code = -32700,
                message = "Parse error: empty request body"
            }
        }))
        return ngx.exit(ngx.HTTP_BAD_REQUEST)
    end

    local success, request = pcall(cjson.decode, body)
    if not success or type(request) ~= "table" then
        ngx.status = 400
        ngx.say(cjson.encode({
            error = {
                code = -32700,
                message = "Parse error: invalid JSON"
            }
        }))
        return ngx.exit(ngx.HTTP_BAD_REQUEST)
    end

    -- Handle both single requests and batch requests
    local requests = request
    if not request[1] then
        requests = {request}
    end

    -- Check each request in the batch
    for _, req in ipairs(requests) do
        if type(req) ~= "table" or not allowed[req.method] then
            ngx.status = 403
            ngx.say(cjson.encode({
                error = {
                    code = -32001,
                    message = "Method not allowed: this method is restricted"
                }
            }))
            return ngx.exit(ngx.HTTP_FORBIDDEN)
        end
    end

    -- If we get here, the request is valid and can be passed through
    return
end

-- Execute the filter
filter_rpc_methods()