# backend/consensus/worker_service.py

import os
import sys
import asyncio
import contextlib
import signal
import time
from contextlib import asynccontextmanager
from typing import Optional

from fastapi import FastAPI
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from backend.env_loader import load_env

from backend.consensus.worker import ConsensusWorker
from backend.consensus import worker_control
from backend.protocol_rpc.message_handler.redis_worker_handler import (
    RedisWorkerMessageHandler,
)
from backend.protocol_rpc.configuration import GlobalConfiguration
from backend.rollup.consensus_service import ConsensusService
import backend.validators as validators
from loguru import logger

from backend.protocol_rpc.app_lifespan import create_genvm_manager

# Configure loguru to route logs correctly for GCP Cloud Logging
# GCP determines severity by stream: stdout=INFO, stderr=ERROR
# Route DEBUG/INFO/WARNING to stdout, ERROR/CRITICAL to stderr
logger.remove()
log_level = os.environ.get("LOG_LEVEL", "INFO").upper()
log_format = "{time:YYYY-MM-DD HH:mm:ss.SSS} | {level: <8} | {name}:{function}:{line} - {message}"

# Non-error logs to stdout (GCP labels as INFO/default)
logger.add(
    sys.stdout,
    format=log_format,
    level=log_level,
    filter=lambda record: record["level"].no < 40,  # Below ERROR (40)
)
# Error logs to stderr (GCP labels as ERROR)
logger.add(
    sys.stderr,
    format=log_format,
    level="ERROR",
)

# Load environment variables
load_env()


def get_db_name(database: str) -> str:
    return "genlayer_state" if database == "genlayer" else database


# Global variables for the worker
worker: Optional[ConsensusWorker] = None
worker_task: Optional[asyncio.Task] = None

# GenVM manager health probe cache (avoid probing on every /health hit)
_genvm_health_last_check: float = 0.0
_genvm_health_last_ok: bool = True
_genvm_health_last_error: str | None = None

# Restart tracking
worker_restart_count: int = 0
worker_last_crash_time: Optional[float] = None
worker_permanently_failed: bool = False

# GenVM Manager consecutive failure tracking
_genvm_consecutive_failures: int = 0
_genvm_failure_unhealthy_threshold: int = int(
    os.environ.get("GENVM_FAILURE_UNHEALTHY_THRESHOLD", "3")
)

# Graceful shutdown flag - set when SIGTERM received
shutting_down: bool = False


def increment_genvm_failure():
    """Increment consecutive GenVM Manager failure counter."""
    global _genvm_consecutive_failures
    _genvm_consecutive_failures += 1
    logger.warning(
        f"GenVM Manager failure count: {_genvm_consecutive_failures}/{_genvm_failure_unhealthy_threshold}"
    )


def reset_genvm_failures():
    """Reset consecutive GenVM Manager failure counter on success."""
    global _genvm_consecutive_failures
    if _genvm_consecutive_failures > 0:
        logger.info(
            f"GenVM Manager success - resetting failure count from {_genvm_consecutive_failures} to 0"
        )
        _genvm_consecutive_failures = 0


def get_genvm_failure_count() -> int:
    """Get current consecutive failure count (for testing)."""
    return _genvm_consecutive_failures


def _get_blocked_tx_unhealthy_after_minutes(transaction_timeout_minutes=None) -> int:
    """Return the liveness threshold for a claimed transaction.

    The worker recovery timeout owns deciding when a transaction is stuck.
    Liveness must stay above that timeout so Kubernetes does not kill a
    legitimately long consensus attempt and force a recovery cycle.
    """
    if isinstance(transaction_timeout_minutes, (int, str)) and not isinstance(
        transaction_timeout_minutes, bool
    ):
        raw_transaction_timeout = transaction_timeout_minutes
    else:
        raw_transaction_timeout = os.getenv("TRANSACTION_TIMEOUT_MINUTES", "30")

    try:
        transaction_timeout = int(raw_transaction_timeout)
    except (TypeError, ValueError):
        transaction_timeout = 30
    if transaction_timeout <= 0:
        transaction_timeout = 30

    try:
        buffer_minutes = int(
            os.getenv("WORKER_BLOCKED_TX_UNHEALTHY_BUFFER_MINUTES", "5")
        )
    except ValueError:
        buffer_minutes = 5
    if buffer_minutes <= 0:
        buffer_minutes = 5

    minimum_threshold = max(14, transaction_timeout + buffer_minutes)

    configured_threshold = os.getenv("WORKER_BLOCKED_TX_UNHEALTHY_AFTER_MINUTES")
    if configured_threshold is None:
        return minimum_threshold

    try:
        configured_threshold_minutes = int(configured_threshold)
    except ValueError:
        return minimum_threshold
    if configured_threshold_minutes <= 0:
        return minimum_threshold

    return max(configured_threshold_minutes, minimum_threshold)


def _get_worker_graceful_shutdown_timeout_seconds() -> int:
    """Return how long shutdown should wait before releasing claimed txs.

    Kubernetes sends SIGKILL when terminationGracePeriodSeconds expires. The
    worker must release claims before that hard deadline, otherwise scale-down
    strands in-flight transactions until the 30m stale-claim recovery path bumps
    recovery_count.
    """
    default_termination_grace = 180
    try:
        termination_grace = int(
            os.getenv(
                "WORKER_TERMINATION_GRACE_SECONDS", str(default_termination_grace)
            )
        )
    except ValueError:
        termination_grace = default_termination_grace
    if termination_grace <= 0:
        termination_grace = default_termination_grace

    try:
        release_buffer = int(os.getenv("WORKER_SHUTDOWN_RELEASE_BUFFER_SECONDS", "30"))
    except ValueError:
        release_buffer = 30
    if release_buffer <= 0:
        release_buffer = 30

    default_timeout = max(1, termination_grace - release_buffer)

    configured_timeout = os.getenv("WORKER_GRACEFUL_SHUTDOWN_TIMEOUT_SECONDS")
    if configured_timeout is None:
        return default_timeout

    try:
        timeout = int(configured_timeout)
    except ValueError:
        return default_timeout
    if timeout <= 0:
        return default_timeout

    # Preserve a release buffer even when the configured value is too close to
    # Kubernetes' hard kill deadline.
    return min(timeout, default_timeout)


def _install_shutdown_signal_handlers() -> None:
    """Flag shutdown on SIGTERM/SIGINT, then let the server handle the signal.

    The worker checks ``shutting_down`` to stop claiming new work. The signal
    must still reach the handler that was installed before ours (uvicorn's):
    that is what makes the server exit and run the lifespan shutdown, which
    releases in-flight claims before Kubernetes sends SIGKILL. Replacing the
    handler outright left the process running until SIGKILL, stranding any
    transaction still in flight until the stale-claim recovery timeout and
    blocking its contract for that long.
    """

    def install(signum: int) -> None:
        previous = signal.getsignal(signum)

        def handle_signal(sig, frame):
            global shutting_down
            logger.warning(f"Received signal {sig}, initiating graceful shutdown...")
            shutting_down = True
            if callable(previous):
                previous(sig, frame)

        signal.signal(signum, handle_signal)

    install(signal.SIGTERM)
    install(signal.SIGINT)


async def _cancel_active_worker_tasks(
    active_worker: ConsensusWorker, timeout_seconds: float = 10.0
) -> bool:
    """Cancel work still running at the shutdown deadline.

    Each task releases its own claim as it unwinds. Returns True once every
    task has stopped. A task that outlives the timeout can still write to its
    transaction, so the caller must leave that claim in place: releasing it
    would let another worker process the same transaction concurrently.
    """
    deadline = time.monotonic() + timeout_seconds
    while True:
        tasks = [task for task in active_worker._active_tasks if not task.done()]
        if not tasks:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            logger.error(
                f"{len(tasks)} worker tasks did not stop within "
                f"{timeout_seconds}s of cancellation; their claims stay in "
                f"place until stale-claim recovery"
            )
            return False
        # Cancel again on every pass: a cancellation delivered while a task
        # is inside a handler that absorbs it would otherwise be lost.
        for task in tasks:
            task.cancel()
        await asyncio.wait(tasks, timeout=min(1.0, remaining))


def _has_unfinished_work(active_worker: ConsensusWorker) -> bool:
    """True while the worker still tracks a transaction or a running task.

    Finished tasks do not count. Only the worker's main loop removes them
    from ``_active_tasks``, and that loop has already exited by the time
    shutdown waits here, so counting them made every shutdown wait out the
    full graceful timeout after its last transaction had completed.
    """
    return bool(active_worker.current_transactions) or any(
        not task.done() for task in active_worker._active_tasks
    )


@asynccontextmanager
async def lifespan(app: FastAPI):
    """Manage the worker lifecycle."""
    global worker, worker_task

    _install_shutdown_signal_handlers()

    logger.info("Starting Consensus Worker Service...")
    print("Starting Consensus Worker Service...")

    # CRITICAL: Kill any orphaned GenVM processes from previous crashes
    # These zombie processes can consume gigabytes of memory outside Docker limits
    logger.info("Cleaning up orphaned GenVM processes from previous crashes...")
    _pkill_rc = os.system(  # noqa: ASYNC221 - one-shot startup orphan cleanup
        "pkill -9 -f 'genvm (llm|web)' 2>/dev/null || true"
    )
    logger.info("GenVM cleanup complete")

    # Database setup
    database_name = "genlayer"
    db_uri = f"postgresql+psycopg2://{os.environ.get('DBUSER')}:{os.environ.get('DBPASSWORD')}@{os.environ.get('DBHOST')}/{get_db_name(database_name)}"

    # Create engine with appropriate pool settings for worker
    engine = create_engine(
        db_uri,
        pool_size=5,  # Smaller pool for worker
        max_overflow=5,
        pool_pre_ping=True,
        pool_recycle=3600,
        pool_timeout=30,
        # Errors are persisted into receipts, so keep bound values out of them.
        hide_parameters=True,
    )

    # Refuse DB writes of tasks claimed before a snapshot restore (stale
    # in-memory state), see backend/consensus/worker_control.py
    worker_control.install_write_fence(engine)

    # Create session factory
    SessionLocal = sessionmaker(
        autocommit=False, autoflush=False, bind=engine, expire_on_commit=False
    )

    def get_session():
        return SessionLocal()

    # Get worker configuration from environment
    worker_id = os.environ.get("WORKER_ID", None)  # Auto-generate if not set
    poll_interval = int(os.environ.get("WORKER_POLL_INTERVAL", "5"))
    transaction_timeout = int(os.environ.get("TRANSACTION_TIMEOUT_MINUTES", "30"))
    redis_url = os.environ.get("REDIS_URL")

    # Validate Redis configuration - REQUIRED for worker service
    if not redis_url:
        error_msg = (
            "FATAL: REDIS_URL environment variable is required for consensus workers. "
            "Consensus workers use Redis pub/sub to broadcast events to RPC instances. "
            "Please set REDIS_URL in your environment (e.g., redis://redis:6379/0)."
        )
        logger.error(error_msg)
        raise RuntimeError(error_msg)

    # Initialize Redis-based message handler for horizontal scaling
    msg_handler = RedisWorkerMessageHandler(
        config=GlobalConfiguration(), worker_id=worker_id, redis_url=redis_url
    )

    # Initialize Redis connection (will raise on failure)
    try:
        await msg_handler.initialize()
        logger.info(f"Worker {msg_handler.worker_id} connected to Redis at {redis_url}")
    except Exception as e:
        error_msg = (
            f"FATAL: Failed to connect to Redis at {redis_url}. "
            f"Consensus workers require Redis for event broadcasting. "
            f"Error: {e}"
        )
        logger.error(error_msg)
        raise RuntimeError(error_msg) from e
    consensus_service = ConsensusService()

    genvm_manager = await create_genvm_manager()

    # Wire up GenVM failure tracking callbacks
    from backend.node.genvm.base import set_genvm_callbacks

    set_genvm_callbacks(
        on_success=reset_genvm_failures,
        on_failure=increment_genvm_failure,
    )
    logger.info("GenVM failure tracking callbacks configured")

    # Initialize validators manager (MUST use global to prevent garbage collection)
    global validators_manager  # Declare before assignment to use the global variable
    validators_manager = validators.Manager(SessionLocal(), genvm_manager)
    await validators_manager.restart()
    logger.info("Validators manager initialized and restarted")

    # Subscribe to validator change events
    async def handle_validator_change(event_data):
        """Reload validators when notified of changes."""
        logger.info(f"Received validator change event: {event_data}")
        await validators_manager.restart()

    # Subscribe to validator events channel
    await msg_handler.subscribe_to_validator_events(handle_validator_change)

    # Callback for graceful shutdown during K8s scale-down
    def should_shutdown_callback():
        """Returns True if graceful shutdown has been requested."""
        return shutting_down

    # Create and start the worker
    worker = ConsensusWorker(
        get_session=get_session,
        msg_handler=msg_handler,
        consensus_service=consensus_service,
        validators_manager=validators_manager,
        genvm_manager=genvm_manager,
        worker_id=worker_id,
        poll_interval=poll_interval,
        transaction_timeout_minutes=transaction_timeout,
        should_shutdown=should_shutdown_callback,
    )

    # Subscribe to control events (pause + release in-flight work while the
    # RPC restores a snapshot, then resume)
    await msg_handler.subscribe_to_worker_control_events(worker.handle_control_event)

    # Liveness lock: lets a snapshot restore confirm this worker is gone (Postgres
    # drops the lock with our connection) instead of guessing from claim age.
    # No claims until it is held.
    liveness = worker_control.WorkerLiveness(engine, worker.worker_id)
    worker.liveness_ok = False
    liveness_task = asyncio.create_task(
        worker_control.maintain_liveness(worker, liveness)
    )

    # Get restart configuration from environment
    max_restarts = int(os.environ.get("WORKER_MAX_RESTARTS", "5"))
    restart_window_seconds = int(os.environ.get("WORKER_RESTART_WINDOW_SECONDS", "300"))
    base_backoff_seconds = float(os.environ.get("WORKER_RESTART_BACKOFF_SECONDS", "5"))

    # Start the worker in a background task with automatic restart on crash
    async def run_worker_with_auto_restart():
        global worker_restart_count, worker_last_crash_time, worker_permanently_failed

        while True:
            try:
                # Reset the running flag in case this is a restart
                worker.running = True
                logger.info(
                    f"Worker {worker.worker_id} starting (restart count: {worker_restart_count})"
                )
                await worker.run()

                # If run() exits normally (worker.stop() was called), break the loop
                if not worker.running:
                    logger.info(f"Worker {worker.worker_id} stopped gracefully")
                    break

            except asyncio.CancelledError:
                # Task was cancelled externally (shutdown), don't restart
                logger.info(
                    f"Worker {worker.worker_id} task cancelled, exiting restart loop"
                )
                raise

            except Exception as e:
                current_time = time.time()

                # Check if we should reset the restart counter (outside restart window)
                if (
                    worker_last_crash_time is not None
                    and current_time - worker_last_crash_time > restart_window_seconds
                ):
                    logger.info(
                        f"Worker {worker.worker_id} crash outside restart window "
                        f"({restart_window_seconds}s), resetting restart counter"
                    )
                    worker_restart_count = 0

                worker_restart_count += 1
                worker_last_crash_time = current_time

                logger.error(
                    f"Worker {worker.worker_id} crashed with exception: {e}",
                    exc_info=True,
                )

                if worker_restart_count > max_restarts:
                    logger.critical(
                        f"Worker {worker.worker_id} exceeded max restarts ({max_restarts}) "
                        f"within {restart_window_seconds}s window. Marking as permanently failed."
                    )
                    worker_permanently_failed = True
                    # Don't re-raise, just exit the loop - health check will report failure
                    break

                # Calculate backoff with exponential increase, capped at 60 seconds
                backoff = min(
                    base_backoff_seconds * (2 ** (worker_restart_count - 1)), 60
                )
                logger.warning(
                    f"Worker {worker.worker_id} will restart in {backoff:.1f}s "
                    f"(attempt {worker_restart_count}/{max_restarts})"
                )

                await asyncio.sleep(backoff)

                logger.info(f"Restarting worker {worker.worker_id}...")

    worker_task = asyncio.create_task(run_worker_with_auto_restart())

    print(f"Consensus Worker {worker.worker_id} started successfully")

    try:
        yield
    finally:
        # CRITICAL: Always cleanup GenVM processes, even on crash
        # This prevents memory leaks from orphaned genvm subprocesses

        # Cleanup on shutdown
        logger.info("Shutting down Consensus Worker Service...")
        print("Shutting down Consensus Worker Service...")

        all_tasks_stopped = True

        # Wait for current transactions to complete (graceful shutdown)
        if worker and _has_unfinished_work(worker):
            tx_count = len(worker.current_transactions)
            task_count = sum(1 for task in worker._active_tasks if not task.done())
            logger.info(
                f"Waiting for {tx_count} transactions / {task_count} tasks to complete before shutdown..."
            )

            # Release claims before Kubernetes' SIGKILL deadline. This gives
            # in-flight work time to complete, but still leaves a buffer for
            # cleanup/requeue if the pod is being scaled down.
            graceful_timeout = _get_worker_graceful_shutdown_timeout_seconds()
            start_time = time.time()

            while (
                _has_unfinished_work(worker)
                and (time.time() - start_time) < graceful_timeout
            ):
                await asyncio.sleep(1)
                elapsed = int(time.time() - start_time)
                if elapsed % 10 == 0:  # Log every 10 seconds
                    logger.info(
                        f"Still waiting for {len(worker.current_transactions)} transactions / "
                        f"{sum(1 for task in worker._active_tasks if not task.done())} "
                        f"tasks to complete ({elapsed}s elapsed)..."
                    )

            if _has_unfinished_work(worker):
                all_tasks_stopped = await _cancel_active_worker_tasks(worker)

            # Only claims whose task has stopped are safe to hand to another
            # worker. If any task is still running we cannot tell which claim
            # is its own, so none of the remaining ones are released.
            if worker.current_transactions and not all_tasks_stopped:
                logger.error(
                    f"Leaving {len(worker.current_transactions)} claims in place: "
                    f"a worker task is still running"
                )
            elif worker.current_transactions:
                logger.warning(
                    f"Graceful shutdown timeout ({graceful_timeout}s) reached. "
                    f"{len(worker.current_transactions)} transactions will be released back to the queue."
                )
                # Actually release the transactions to free the DB locks
                for tx_hash in list(worker.current_transactions.keys()):
                    try:
                        with worker.get_session() as release_session:
                            worker.release_transaction(release_session, tx_hash)
                        logger.info(
                            f"Successfully released transaction {tx_hash} during shutdown"
                        )
                    except Exception as e:
                        logger.exception(
                            f"Failed to release transaction {tx_hash} during shutdown: {e}"
                        )
                # Clear worker state
                worker.current_transactions.clear()

        # Safety net: nothing this worker still owns in the database may
        # outlive it, or that contract stays blocked until stale-claim
        # recovery. Skipped while a task is still running, for the same reason
        # as above.
        if worker and all_tasks_stopped:
            try:
                with worker.get_session() as release_session:
                    leftover = worker.release_owned_claims(release_session)
                if leftover:
                    logger.warning(
                        f"Gave up {len(leftover)} claims still held at shutdown: "
                        f"{', '.join(leftover)}"
                    )
            except Exception as e:
                logger.exception(f"Failed to give up remaining claims at shutdown: {e}")

        if worker:
            worker.stop()

        if worker_task:
            worker_task.cancel()
            try:
                await worker_task
            except asyncio.CancelledError:
                pass

        # Terminate validators manager to shut down background tasks
        if validators_manager:
            try:
                logger.info("Terminating validators manager and GenVM subprocesses...")
                await validators_manager.terminate()
                logger.info("Validators manager terminated successfully")
            except Exception as e:
                logger.error(f"Error terminating validators manager: {e}")

        # Drop the liveness lock last: in-flight work has been handled above
        liveness_task.cancel()
        with contextlib.suppress(BaseException):
            await liveness_task
        await asyncio.to_thread(liveness.close)

        # Clean up message handler
        if msg_handler:
            try:
                await msg_handler.close()
            except Exception as e:
                logger.error(f"Error closing message handler: {e}")

        # Final safety check: Kill any remaining genvm processes
        logger.info("Final cleanup: killing any remaining GenVM processes...")
        os.system(  # noqa: ASYNC221 - one-shot shutdown orphan cleanup
            "pkill -9 -f 'genvm (llm|web)' 2>/dev/null || true"
        )
        logger.info("GenVM cleanup complete")

        print("Consensus Worker Service stopped")

        await genvm_manager.close()


SENTRY_DSN = os.getenv("SENTRY_DSN", None)
if SENTRY_DSN:
    import sentry_sdk

    sentry_sdk.init(
        dsn=SENTRY_DSN,
        # Add data like request headers and IP for users,
        # see https://docs.sentry.io/platforms/python/data-management/data-collected/ for more info
        send_default_pii=True,
        # Set traces_sample_rate to 1.0 to capture 100%
        # of transactions for tracing.
        traces_sample_rate=1.0,
        # Set profile_session_sample_rate to 1.0 to profile 100%
        # of profile sessions.
        profile_session_sample_rate=1.0,
        # Set profile_lifecycle to "trace" to automatically
        # run the profiler on when there is an active transaction
        profile_lifecycle="trace",
    )

# Create FastAPI app
app = FastAPI(title="Consensus Worker Service", version="1.0.0", lifespan=lifespan)
start_time = time.time()


@app.get("/health")
def health_check():
    """Health check endpoint for the worker.

    This is intentionally a sync (def) endpoint so FastAPI runs it in a
    threadpool, independent of the asyncio event loop.  This guarantees
    the liveness probe can respond even when the event loop is blocked by
    long-running synchronous DB operations in the consensus worker.
    """
    import psutil
    from datetime import datetime, timezone
    from fastapi.responses import JSONResponse
    from urllib.request import urlopen, Request
    from urllib.error import URLError

    global worker, worker_task, worker_restart_count, worker_permanently_failed
    global _genvm_health_last_check, _genvm_health_last_ok, _genvm_health_last_error

    if worker is None:
        return {"status": "initializing", "worker_id": None}

    # Check if worker has permanently failed (exceeded max restarts)
    if worker_permanently_failed:
        return JSONResponse(
            status_code=503,
            content={
                "status": "failed",
                "worker_id": worker.worker_id,
                "error": "max_restarts_exceeded",
                "restart_count": worker_restart_count,
            },
        )

    # Check if worker task has died and isn't restarting
    if worker_task and worker_task.done():
        # Worker task finished unexpectedly - this is a failure
        error_type = "unknown"
        error_message = ""
        try:
            # This will re-raise any exception from the task
            worker_task.result()
        except asyncio.CancelledError as e:
            # CancelledError inherits from BaseException, not Exception
            error_type = "CancelledError"
            error_message = str(e) or "task was cancelled"
            logger.error(f"Worker task was cancelled: {error_message}")
        except BaseException as e:
            # Catch all exceptions including SystemExit, KeyboardInterrupt
            error_type = type(e).__name__
            error_message = str(e)
            logger.error(f"Worker task died with {error_type}: {error_message}")
        return JSONResponse(
            status_code=503,
            content={
                "status": "failed",
                "worker_id": worker.worker_id,
                "error": "worker_task_died",
                "error_type": error_type,
                "error_message": error_message[:500] if error_message else "",
                "restart_count": worker_restart_count,
            },
        )

    # Get basic metrics
    metrics = {}
    try:
        process = psutil.Process()
        metrics = {
            "memory_mb": round(process.memory_info().rss / 1024 / 1024, 2),
            "cpu_percent": round(process.cpu_percent(), 2),
            "memory_percent": round(process.memory_percent(), 2),
        }
    except:
        pass

    # Probe local GenVM manager responsiveness.
    # Uses urllib (sync) instead of aiohttp since this runs in a threadpool.
    try:
        now = time.time()
        probe_interval_s = float(
            os.getenv("GENVM_MANAGER_HEALTH_PROBE_INTERVAL_SECONDS", "5")
        )
        if now - _genvm_health_last_check >= probe_interval_s:
            _genvm_health_last_check = now
            status_url = os.getenv(
                "GENVM_MANAGER_STATUS_URL", "http://127.0.0.1:3999/status"
            )
            timeout_s = float(os.getenv("GENVM_MANAGER_HEALTH_TIMEOUT_SECONDS", "2"))
            try:
                resp = urlopen(Request(status_url), timeout=timeout_s)
                if resp.status != 200:
                    _genvm_health_last_ok = False
                    _genvm_health_last_error = (
                        f"genvm_manager_status_http_{resp.status}"
                    )
                else:
                    _genvm_health_last_ok = True
                    _genvm_health_last_error = None
                resp.close()
            except (URLError, OSError, TimeoutError) as exc:
                _genvm_health_last_ok = False
                _genvm_health_last_error = f"genvm_manager_status_error: {exc}"

        if not _genvm_health_last_ok:
            return JSONResponse(
                status_code=503,
                content={
                    "status": "unhealthy",
                    "worker_id": worker.worker_id,
                    "error": "genvm_manager_unresponsive",
                    "detail": _genvm_health_last_error,
                },
            )
    except Exception as e:
        # Don't fail health checks due to probe implementation issues
        logger.warning(f"GenVM health probe failed unexpectedly: {e}")

    # Check consecutive GenVM execution failures (triggers pod restart)
    if _genvm_consecutive_failures >= _genvm_failure_unhealthy_threshold:
        return JSONResponse(
            status_code=503,
            content={
                "status": "unhealthy",
                "worker_id": worker.worker_id,
                "error": "genvm_consecutive_failures",
                "count": _genvm_consecutive_failures,
                "threshold": _genvm_failure_unhealthy_threshold,
            },
        )

    # Get current transactions info with time calculation
    # Check if ANY transaction is blocked for too long
    current_txs = []
    if worker.current_transactions:
        blocked_tx_unhealthy_after_minutes = _get_blocked_tx_unhealthy_after_minutes(
            getattr(worker, "transaction_timeout_minutes", None)
        )
        blocked_tx_unhealthy_after_seconds = blocked_tx_unhealthy_after_minutes * 60

        for tx_hash, tx_info in worker.current_transactions.items():
            tx = tx_info.copy()
            if tx.get("blocked_at"):
                try:
                    blocked_at = tx["blocked_at"]

                    # Handle both datetime objects and ISO strings
                    if isinstance(blocked_at, str):
                        blocked_at = datetime.fromisoformat(
                            blocked_at.replace("Z", "+00:00")
                        )

                    # Convert to naive UTC datetime for comparison
                    if blocked_at.tzinfo is not None:
                        blocked_at = blocked_at.replace(tzinfo=None)

                    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
                    elapsed = now_utc - blocked_at

                    # Check if blocked for too long - pod is unhealthy
                    if elapsed.total_seconds() > blocked_tx_unhealthy_after_seconds:
                        return JSONResponse(
                            status_code=500,
                            content={
                                "status": "unhealthy",
                                "worker_id": worker.worker_id,
                                "error": f"Transaction {tx_hash} blocked for more than {blocked_tx_unhealthy_after_minutes} minutes",
                                "blocked_duration_seconds": elapsed.total_seconds(),
                            },
                        )

                    # Format as human-readable time ago
                    minutes = int(elapsed.total_seconds() / 60)
                    if minutes < 60:
                        tx["blocked_at"] = f"{minutes}m ago"
                    else:
                        hours = minutes // 60
                        tx["blocked_at"] = f"{hours}h ago"
                except Exception as e:
                    # Log the error but don't fail the health check
                    logger.error(f"Error parsing blocked_at timestamp: {e}")
            current_txs.append(tx)

    return {
        "status": "healthy" if worker.running else "stopping",
        "worker_id": worker.worker_id,
        "current_transactions": current_txs,
        "active_task_count": len(worker._active_tasks),
        "max_parallel_txs": worker.max_parallel_txs,
        "restart_count": worker_restart_count,
        "generic_error_retries": (
            len(worker._generic_error_retries)
            if hasattr(worker, "_generic_error_retries")
            else 0
        ),
        **metrics,
    }


@app.get("/status")
async def worker_status():
    """Get detailed status of the worker."""
    global worker, worker_restart_count, worker_last_crash_time, worker_permanently_failed

    if worker is None:
        return {"error": "Worker not initialized"}

    return {
        "worker_id": worker.worker_id,
        "running": worker.running,
        "poll_interval": worker.poll_interval,
        "transaction_timeout_minutes": worker.transaction_timeout_minutes,
        "max_parallel_txs": worker.max_parallel_txs,
        "active_task_count": len(worker._active_tasks),
        "current_transaction_count": len(worker.current_transactions),
        "restart_count": worker_restart_count,
        "last_crash_time": worker_last_crash_time,
        "permanently_failed": worker_permanently_failed,
    }


@app.get("/stop")
async def stop_worker():
    """Gracefully stop the worker. Used by K8s preStop lifecycle hook."""
    global worker

    if worker:
        worker.stop()
        return {"message": f"Worker {worker.worker_id} stopping"}

    return {"error": "No worker to stop"}


if __name__ == "__main__":
    import uvicorn

    # Run the worker service
    uvicorn.run(
        "worker_service:app",
        host="0.0.0.0",
        port=int(os.getenv("WORKER_PORT", "4001")),
        log_level=os.getenv("LOG_LEVEL", "info").lower(),
        reload=False,
    )
