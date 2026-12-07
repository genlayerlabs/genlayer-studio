#!/bin/bash
set -euo pipefail

# This script is PID 1 until the final exec, and the kernel does not deliver
# SIGTERM to PID 1 unless it has a handler. Precompiling takes minutes on a
# fresh node. Without this trap, a pod deleted meanwhile (scale-down right
# after scale-up) lost its only SIGTERM, finished precompiling, started the
# worker inside its termination grace period, claimed a transaction and was
# SIGKILLed seconds later. The claim then blocked that contract until
# stale-claim recovery, 30 minutes later.
child_pid=""
terminate() {
    echo "Termination requested during startup; exiting before the worker starts."
    if [[ -n "$child_pid" ]]; then
        kill -TERM "$child_pid" 2>/dev/null || true
    fi
    exit 143
}
trap terminate TERM INT

# Run a long step in the background and wait on it: bash only runs a trap
# between commands, so a foreground child would delay it until it finished.
run_interruptible() {
    "$@" &
    child_pid=$!
    wait "$child_pid"
    child_pid=""
}

GENVM_RESOLVED_PIN=""
if [[ -s /genvm/version ]]; then
    GENVM_RESOLVED_PIN="$(head -n 1 /genvm/version)"
fi
GENVM_CACHE_VERSION="${GENVM_RESOLVED_PIN:-${GENVM_EXECUTOR_VERSION_NAME:-${GENVM_TAG:-unknown}}}"
CACHE_MARKER_NAME=".precompiled-${GENVM_CACHE_VERSION}-$(uname -m)"

# One cache_dir per executor version; older Studios' shared pc/ dir is never touched.
mapfile -t GENVM_CACHE_DIRS < <(find /genvm -name genvm.yaml -exec sed -n 's|^cache_dir:[[:space:]]*||p' {} + | sort -u)

needs_precompile=0
if [[ ${#GENVM_CACHE_DIRS[@]} -eq 0 ]]; then
    needs_precompile=1
fi
for cache_dir in "${GENVM_CACHE_DIRS[@]}"; do
    mkdir -p "$cache_dir"
    if [[ ! -f "$cache_dir/$CACHE_MARKER_NAME" ]]; then
        needs_precompile=1
    fi
done

if [[ "$needs_precompile" == "0" ]]; then
    echo "GenVM ${GENVM_CACHE_VERSION} already precompiled for this host, skipping."
else
    echo "Precompiling GenVM ${GENVM_CACHE_VERSION} for host CPU..."
    if [[ -x /genvm/bin/genvm-post-install ]]; then
        run_interruptible /genvm/bin/genvm-post-install --default-steps false --precompile true
    else
        run_interruptible /genvm/bin/post-install.py --default-steps false --precompile true
    fi
    for cache_dir in "${GENVM_CACHE_DIRS[@]}"; do
        touch "$cache_dir/$CACHE_MARKER_NAME"
    done
    echo "Precompilation complete."
fi

# The worker installs its own handlers; from here on it owns shutdown.
trap - TERM INT
exec python3 -m backend.consensus.run_worker
