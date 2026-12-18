"""Run with GENVMROOT pointing at the installed third_party/genvm/version release.

    GENVMROOT=/path/to/genvm pytest -q tests/test_genvm_custom_provider.py

This standalone integration test needs neither Docker nor a running Studio.
Only the manager subprocess receives PROBE_TOKEN. A matching bearer header
therefore exercises /module/start expansion inside meta.custom_providers,
the real Lua bindings and Studio's custom request path.
"""

import asyncio
import json
import os
from pathlib import Path
import secrets
from unittest.mock import Mock

import pytest
import yaml
from aiohttp import web
from aiohttp.test_utils import TestServer

from backend.node.base import Manager as GenVMManager
from backend.node.genvm.origin import calldata, logger
from backend.validators import Manager


async def _connect(port):
    # Both listeners start asynchronously. The enclosing timeout bounds retries.
    while True:
        try:
            return await asyncio.open_connection("127.0.0.1", port)
        except ConnectionRefusedError:
            await asyncio.sleep(0.05)


async def _prompt(port, host_data):
    # GenVM's module protocol is a validator hello followed by a Prompt,
    # each framed with a big-endian byte count and encoded as calldata.
    reader, writer = await _connect(port)
    try:
        hello = {
            "genvm_id": 1,
            "role": "Validator",
            "host_data": {**host_data, "tx_id": "probe"},
            "gas_data": {},
            "initial_time_units_allocation": 60,
        }
        prompt = {
            "Prompt": {
                "payload": {"prompt": "probe", "images": []},
                "remaining_time_fee_gen_wei": 10**18,
            }
        }
        for message in (hello, prompt):
            data = calldata.encode(message)
            writer.write(len(data).to_bytes(4, "big") + data)
        await writer.drain()
        size = int.from_bytes(await reader.readexactly(4), "big")
        return calldata.decode(await reader.readexactly(size))
    finally:
        writer.close()
        await writer.wait_closed()


@pytest.mark.asyncio
@pytest.mark.parametrize("echo_header", [False, True])
async def test_custom_provider_auth_and_failure_logs(
    tmp_path, unused_tcp_port_factory, echo_header
):
    if not os.getenv("GENVMROOT"):
        pytest.skip("set GENVMROOT to run the real GenVM manager")
    root = Path(os.environ["GENVMROOT"]).resolve()
    token = secrets.token_hex(24)
    authenticated = []

    async def fail(request):
        header = request.headers.get("Authorization")
        authenticated.append(header == f"Bearer {token}")
        # A provider may echo credentials in its failure response.
        return web.json_response(
            {"error": header if echo_header else "unavailable"}, status=500
        )

    app = web.Application()
    app.router.add_post("/infer", fail)
    manager_port = unused_tcp_port_factory()
    module_port = unused_tcp_port_factory()
    log = tmp_path / "manager.log"
    manager = GenVMManager()
    manager.url = f"http://127.0.0.1:{manager_port}"
    manager.logger = logger.StderrLogger(min_level="info")
    manager.llm_config_base = yaml.safe_load(
        (root / "config/genvm-module-llm.yaml").read_text()
    )
    manager.llm_config_base.update(
        lua_script_path=str(Path("backend/node/llm.lua").resolve()),
        bind_address=f"127.0.0.1:{module_port}",
        vm_count=1,
    )
    async with TestServer(app) as server, asyncio.timeout(15):
        validators = Manager(Mock(), manager)
        snapshot = await validators._get_snap_from_registry(
            [
                {
                    "address": "0xabc",
                    "stake": 8,
                    "provider": "probe",
                    "model": "probe-model",
                    "config": {},
                    "plugin": "custom",
                    "plugin_config": {
                        "api_key_env_var": "PROBE_TOKEN",
                        "api_url": str(server.make_url("/infer")),
                    },
                }
            ]
        )
        with log.open("wb") as output:
            manager.proc = await asyncio.create_subprocess_exec(
                root / "bin/genvm-modules",
                "manager",
                "--port",
                str(manager_port),
                env={"PROBE_TOKEN": token},
                stdout=output,
                stderr=asyncio.subprocess.STDOUT,
            )
            try:
                _, writer = await _connect(manager_port)
                writer.close()
                await writer.wait_closed()
                await validators._change_providers_from_snapshot(snapshot)
                result = await _prompt(module_port, snapshot.nodes[0].genvm_host_data)
            finally:
                if manager.proc.returncode is None:
                    await manager.close()

    assert authenticated == [True]
    assert token not in repr(result)
    error = json.loads(result["FatalError"])
    assert error["causes"] == ["NO_PROVIDER_FOR_PROMPT"]
    assert error["ctx"]["primary_error"]["status"] == 500
    logs = log.read_text()
    assert "NO_PROVIDER_FOR_PROMPT" in logs
    assert token not in logs
