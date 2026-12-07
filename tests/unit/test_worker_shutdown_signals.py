"""Shutdown signal handling for the consensus worker service.

A worker that receives SIGTERM must both stop claiming work and let the
server exit, so the lifespan shutdown releases in-flight claims before
Kubernetes sends SIGKILL. A claim that is never released blocks its contract
until the stale-claim recovery timeout (30 minutes in production).
"""

import asyncio
import os
import queue
import signal
import subprocess
import sys
import textwrap
import threading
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
    # Read the child's output on a thread: readline() has no timeout, so
    # reading inline would hang past the deadline if startup stalls.
    lines: "queue.Queue[str | None]" = queue.Queue()

    def pump_output():
        assert process.stdout is not None
        for line in process.stdout:
            lines.put(line)
        lines.put(None)

    reader = threading.Thread(target=pump_output, daemon=True)
    reader.start()

    def output_until(marker: str, timeout: float) -> tuple[bool, str]:
        seen = []
        deadline = time.monotonic() + timeout
        while True:
            # Checked before every read: a child that keeps printing would
            # otherwise keep the queue non-empty and outrun the deadline.
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False, "".join(seen)
            try:
                line = lines.get(timeout=remaining)
            except queue.Empty:
                return False, "".join(seen)
            if line is None:
                return False, "".join(seen)
            seen.append(line)
            if marker in line:
                return True, "".join(seen)

    try:
        started, startup_output = output_until("STARTED", timeout=60)
        assert started, f"app did not start: {startup_output}"

        process.send_signal(signal.SIGTERM)
        cleaned_up, shutdown_output = output_until("CLEANUP flag=True", timeout=20)
        assert cleaned_up, f"lifespan cleanup did not run: {shutdown_output}"
        try:
            process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            pytest.fail("worker service did not exit after SIGTERM")
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
        reader.join(timeout=5)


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

    stopped = await worker_service._cancel_active_worker_tasks(
        fake_worker, timeout_seconds=5
    )

    assert stopped is True
    assert sorted(released) == ["0xa", "0xb"]
    assert all(task.cancelled() for task in tasks)


@pytest.mark.asyncio
async def test_cancel_active_worker_tasks_reports_a_task_that_ignores_cancel():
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

    stopped = await worker_service._cancel_active_worker_tasks(
        fake_worker, timeout_seconds=0.1
    )

    # The caller must keep this task's claim: it can still write.
    assert stopped is False
    assert not task.done()
    release.set()
    await task


@pytest.mark.asyncio
async def test_cancel_active_worker_tasks_retries_an_absorbed_cancellation():
    absorbed = []

    async def absorbs_first_cancel():
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            absorbed.append("first")
        await asyncio.sleep(3600)

    task = asyncio.create_task(absorbs_first_cancel())
    await asyncio.sleep(0)
    fake_worker = SimpleNamespace(_active_tasks={task})

    stopped = await worker_service._cancel_active_worker_tasks(
        fake_worker, timeout_seconds=5
    )

    assert stopped is True
    assert absorbed == ["first"]
    assert task.cancelled()


@pytest.mark.asyncio
async def test_finished_tasks_do_not_count_as_unfinished_work():
    finished = asyncio.create_task(asyncio.sleep(0))
    await finished
    fake_worker = SimpleNamespace(current_transactions={}, _active_tasks={finished})

    assert worker_service._has_unfinished_work(fake_worker) is False


@pytest.mark.asyncio
async def test_a_running_task_counts_as_unfinished_work():
    running = asyncio.create_task(asyncio.sleep(3600))
    fake_worker = SimpleNamespace(current_transactions={}, _active_tasks={running})
    try:
        assert worker_service._has_unfinished_work(fake_worker) is True
    finally:
        running.cancel()


def test_a_tracked_transaction_counts_as_unfinished_work():
    fake_worker = SimpleNamespace(
        current_transactions={"0xa": {"hash": "0xa"}}, _active_tasks=set()
    )

    assert worker_service._has_unfinished_work(fake_worker) is True


def test_run_worker_handles_sigterm_before_the_server_starts():
    """A stop request during the entry point's imports must not be dropped."""
    script = textwrap.dedent(
        """
        import os, signal, sys
        import backend.consensus.run_worker as run_worker
        assert signal.getsignal(signal.SIGTERM) is run_worker._exit_on_early_signal
        os.kill(os.getpid(), signal.SIGTERM)
        signal.pause()
        sys.exit(1)
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=os.getcwd(),
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert result.returncode == 128 + signal.SIGTERM, result.stderr
