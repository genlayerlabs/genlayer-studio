#!/usr/bin/env python3
"""
Entry point for running the consensus worker with proper logging configuration.
This script configures uvicorn logging before starting the worker service.
"""

import os
import signal
import sys


def _exit_on_early_signal(signum, frame):
    """Exit if asked to stop before the server has taken over signal handling.

    This process is PID 1 in its container, and the kernel drops SIGTERM for
    PID 1 while no handler is installed. Until uvicorn installs its own, a
    termination request sent during the imports below would be lost and the
    worker would start, and claim transactions, inside a pod that is already
    being deleted.
    """
    raise SystemExit(128 + signum)


signal.signal(signal.SIGTERM, _exit_on_early_signal)

# Add the app directory to the path
sys.path.insert(0, "/app")

from backend.protocol_rpc.logging_config import get_uvicorn_log_config


def main():
    import uvicorn

    port = int(os.getenv("WORKER_PORT", "4001"))
    log_level = os.getenv("LOG_LEVEL", "info").lower()

    uvicorn.run(
        "backend.consensus.worker_service:app",
        host="0.0.0.0",
        port=port,
        log_level=log_level,
        log_config=get_uvicorn_log_config(),
    )


if __name__ == "__main__":
    main()
