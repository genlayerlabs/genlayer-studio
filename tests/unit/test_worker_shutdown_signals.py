"""Shutdown signal handling for the consensus worker service.

A worker that receives SIGTERM must both stop claiming work and let the
server exit, so the lifespan shutdown releases in-flight claims before
Kubernetes sends SIGKILL. A claim that is never released blocks its contract
until the stale-claim recovery timeout (30 minutes in production).
"""

import asyncio
import os
import signal
import subprocess
import sys
import textwrap
import time
from types import SimpleNamespace

import pytest

import backend.consensus.worker_service as worker_service


@pytest.fixture
def restore_signal_handlers():
    saved = {
        signum: signal.getsignal(signum) for signum in (signal.SIGTERM, signal.SIGINT)
    }
    saved_flag = worker_service.shutting_down
    try:
        yield
    finally:
        for signum, handler in saved.items():
            signal.signal(signum, handler)
        worker_service.shutting_down = saved_flag


@pytest.mark.parametrize("signum", [signal.SIGTERM, signal.SIGINT])
def test_signal_sets_flag_and_reaches_previous_handler(signum, restore_signal_handlers):
    received = []
    signal.signal(signum, lambda sig, frame: received.append(sig))
    worker_service.shutting_down = False

    worker_service._install_shutdown_signal_handlers()
    os.kill(os.getpid(), signum)
    # Give the interpreter a chance to run the Python-level handler.
    deadline = time.time() + 2
    while not received and time.time() < deadline:
        time.sleep(0.01)

    assert worker_service.shutting_down is True
    assert received == [signum]


def test_signal_handler_tolerates_non_callable_previous_handler(
    restore_signal_handlers,
):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    worker_service.shutting_down = False

    worker_service._install_shutdown_signal_handlers()
    signal.getsignal(signal.SIGTERM)(signal.SIGTERM, None)

    assert worker_service.shutting_down is True


def test_sigterm_runs_lifespan_shutdown_under_uvicorn(tmp_path):
    """Regression: the server must exit on SIGTERM and run lifespan cleanup."""
    app_file = tmp_path / "sigterm_app.py"
    app_file.write_text(
        textwrap.dedent(
            """
            from contextlib import asynccontextmanager

            from fastapi import FastAPI

            import backend.consensus.worker_service as worker_service


            @asynccontextmanager
            async def lifespan(app):
                worker_service._install_shutdown_signal_handlers()
                print("STARTED", flush=True)
                try:
                    yield
                finally:
                    print(f"CLEANUP flag={worker_service.shutting_down}", flush=True)


            app = FastAPI(lifespan=lifespan)
            """
        )
    )
    repo_root = os.path.dirname(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    )
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(tmp_path), repo_root, env.get("PYTHONPATH", "")]
    )
    process = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import uvicorn; uvicorn.run('sigterm_app:app', host='127.0.0.1', "
            "port=0, log_level='warning')",
        ],
        cwd=repo_root,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        assert process.stdout is not None
        started = False
        deadline = time.time() + 60
        lines = []
        while time.time() < deadline:
            line = process.stdout.readline()
            if not line:
                break
            lines.append(line)
            if "STARTED" in line:
                started = True
                break
        assert started, f"app did not start: {''.join(lines)}"

        process.send_signal(signal.SIGTERM)
        try:
            remaining, _ = process.communicate(timeout=20)
        except subprocess.TimeoutExpired:
            pytest.fail("worker service did not exit after SIGTERM")
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()

    assert "CLEANUP flag=True" in remaining


@pytest.mark.asyncio
async def test_cancel_active_worker_tasks_lets_tasks_release_their_claims():
    released = []

    async def in_flight(tx_hash):
        try:
            await asyncio.sleep(3600)
        finally:
            released.append(tx_hash)

    finished = asyncio.create_task(asyncio.sleep(0))
    await finished
    tasks = {
        asyncio.create_task(in_flight("0xa")),
        asyncio.create_task(in_flight("0xb")),
    }
    await asyncio.sleep(0)
    fake_worker = SimpleNamespace(_active_tasks=tasks | {finished})

    await worker_service._cancel_active_worker_tasks(fake_worker, timeout_seconds=5)

    assert sorted(released) == ["0xa", "0xb"]
    assert all(task.cancelled() for task in tasks)


@pytest.mark.asyncio
async def test_cancel_active_worker_tasks_returns_when_a_task_ignores_cancel():
    release = asyncio.Event()

    async def stubborn():
        while not release.is_set():
            try:
                await asyncio.sleep(3600)
            except asyncio.CancelledError:
                await release.wait()

    task = asyncio.create_task(stubborn())
    await asyncio.sleep(0)
    fake_worker = SimpleNamespace(_active_tasks={task})

    await worker_service._cancel_active_worker_tasks(fake_worker, timeout_seconds=0.1)

    assert not task.done()
    release.set()
    await task
