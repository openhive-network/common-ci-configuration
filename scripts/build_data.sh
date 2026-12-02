#!/bin/bash
# build_data.sh - Prepare blockchain data for CI testing
#
# This script prepares a data directory with block_log and runs a replay
# to generate the blockchain state needed for testing.
#
# Usage: build_data.sh <image> [OPTIONS]
#
# Required:
#   <image>                         Docker image to use for replay
#
# Options:
#   --data-cache=PATH               Directory for data and shared memory
#   --block-log-source-dir=PATH     Directory containing block_log
#   --config-ini-source=PATH        Path to config.ini file
#   --run-script=PATH               Path to run script (default: auto-detect)
#   --stop-at-block=N               Block number to stop at (default: 5000000)
#   --help                          Display this help screen
#
# Environment variables:
#   HIVE_NETWORK_TYPE               Network type (mainnet/testnet/mirrornet)
#   HAF_CI_MODE                     Set to 1 for HAF CI mode
#   COMMON_CI_CONFIG_REF            Git ref for fetching scripts (default: develop)
#   MAX_LOCK_WAIT                   Max seconds to wait for lock (default: 3600)
#   LOCK_WAIT_INTERVAL              Seconds between lock checks (default: 60)

set -xeuo pipefail

SCRIPTPATH="$( cd -- "$(dirname "$0")" >/dev/null 2>&1 ; pwd -P )"

# Try to source common.sh if available (for logging), but don't fail if missing
export LOG_FILE="${LOG_FILE:-build_data.log}"
if [[ -f "$SCRIPTPATH/../common.sh" ]]; then
    # shellcheck source=/dev/null
    source "$SCRIPTPATH/../common.sh"
elif [[ -f "$SCRIPTPATH/common.sh" ]]; then
    # shellcheck source=/dev/null
    source "$SCRIPTPATH/common.sh"
fi

IMG=""
DATA_CACHE=""
CONFIG_INI_SOURCE=""
BLOCK_LOG_SOURCE_DIR=""
RUN_SCRIPT=""
STOP_AT_BLOCK="${STOP_AT_BLOCK:-5000000}"
COMMON_CI_REF="${COMMON_CI_CONFIG_REF:-develop}"

print_help () {
    echo "Usage: $0 <image> [OPTION[=VALUE]]..."
    echo
    echo "Prepares blockchain data for CI testing by running a replay."
    echo
    echo "OPTIONS:"
    echo "  --data-cache=PATH             Directory where data and shared memory should be stored"
    echo "  --block-log-source-dir=PATH   Directory containing block_log for initial replay"
    echo "  --config-ini-source=PATH      Path to config.ini configuration file"
    echo "  --run-script=PATH             Path to run script (e.g., run_hived_img.sh)"
    echo "  --stop-at-block=N             Block number to stop replay at (default: 5000000)"
    echo "  --help                        Display this help screen and exit"
    echo
    echo "ENVIRONMENT:"
    echo "  HIVE_NETWORK_TYPE             Network type: mainnet, testnet, or mirrornet"
    echo "  HAF_CI_MODE                   Set to 1 to enable HAF CI mode"
    echo "  COMMON_CI_CONFIG_REF          Git ref for common-ci-configuration (default: develop)"
    echo "  MAX_LOCK_WAIT                 Max seconds to wait for lock file (default: 3600)"
    echo "  LOCK_WAIT_INTERVAL            Seconds between lock file checks (default: 60)"
    echo
}

while [ $# -gt 0 ]; do
  case "$1" in
    --data-cache=*)
        DATA_CACHE="${1#*=}"
        echo "using DATA_CACHE $DATA_CACHE"
        ;;
    --block-log-source-dir=*)
        BLOCK_LOG_SOURCE_DIR="${1#*=}"
        echo "using BLOCK_LOG_SOURCE_DIR $BLOCK_LOG_SOURCE_DIR"
        ;;
    --config-ini-source=*)
        CONFIG_INI_SOURCE="${1#*=}"
        echo "using CONFIG_INI_SOURCE $CONFIG_INI_SOURCE"
        ;;
    --run-script=*)
        RUN_SCRIPT="${1#*=}"
        echo "using RUN_SCRIPT $RUN_SCRIPT"
        ;;
    --stop-at-block=*)
        STOP_AT_BLOCK="${1#*=}"
        echo "using STOP_AT_BLOCK $STOP_AT_BLOCK"
        ;;
    --help)
        print_help
        exit 0
        ;;
    *)
        if [ -z "$IMG" ]; then
          IMG="$1"
        else
          echo "ERROR: '$1' is not a valid option/positional argument"
          echo
          print_help
          exit 2
        fi
        ;;
    esac
    shift
done

if [[ -z "$IMG" ]]; then
    echo "ERROR: Docker image is required"
    print_help
    exit 1
fi

if [[ -z "$DATA_CACHE" ]]; then
    echo "ERROR: --data-cache is required"
    print_help
    exit 1
fi

# Auto-detect run script if not specified
if [[ -z "$RUN_SCRIPT" ]]; then
    # Try common locations
    for candidate in \
        "$SCRIPTPATH/../run_hived_img.sh" \
        "$SCRIPTPATH/run_hived_img.sh" \
        "${SCRIPTS_PATH:-}/run_hived_img.sh" \
        "${SUBMODULE_DIR:-}/scripts/run_hived_img.sh" \
        "${CI_PROJECT_DIR:-}/hive/scripts/run_hived_img.sh" \
        "${CI_PROJECT_DIR:-}/scripts/run_hived_img.sh"; do
        if [[ -x "$candidate" ]]; then
            RUN_SCRIPT="$candidate"
            echo "Auto-detected RUN_SCRIPT: $RUN_SCRIPT"
            break
        fi
    done

    if [[ -z "$RUN_SCRIPT" ]]; then
        # Fallback: fetch run_hived_img.sh and common.sh from hive repo
        echo "run_hived_img.sh not found locally, fetching from hive repo..."
        HIVE_SCRIPTS_REF="${HIVE_SCRIPTS_REF:-develop}"
        HIVE_RAW_URL="https://gitlab.syncad.com/hive/hive/-/raw/${HIVE_SCRIPTS_REF}/scripts"
        HIVE_SCRIPTS_DIR="/tmp/hive-scripts"
        mkdir -p "$HIVE_SCRIPTS_DIR"

        # Fetch run_hived_img.sh and its dependency common.sh
        for script in run_hived_img.sh common.sh; do
            echo "Fetching $script from hive@${HIVE_SCRIPTS_REF}..."
            curl -fsSL "${HIVE_RAW_URL}/${script}" -o "$HIVE_SCRIPTS_DIR/$script"
            chmod +x "$HIVE_SCRIPTS_DIR/$script"
        done

        RUN_SCRIPT="$HIVE_SCRIPTS_DIR/run_hived_img.sh"
        echo "Using fetched run_hived_img.sh from: $RUN_SCRIPT"
    fi
fi

# Wait for any other replay to finish (with timeout and stale detection)
MAX_WAIT_SECONDS=${MAX_LOCK_WAIT:-3600}  # Default 60 minutes
WAIT_INTERVAL=${LOCK_WAIT_INTERVAL:-60}
WAITED=0
LOCK_FILE="$DATA_CACHE/replay_running"
JOB_ID="${CI_JOB_ID:-$$}"
# replay_running is created only while holding this guard, so a check of the lock and the
# claim (or a stale removal and the claim) cannot interleave with another job's claim.
# It lives beside DATA_CACHE so it never enters cache tars, and is never removed: a removed
# and recreated flock file would let two jobs hold "the" guard at once.
CLAIM_GUARD="${DATA_CACHE%/}.replay_claim"

# cache-manager get holds an exclusive lock on DATA_CACHE.lock while it extracts into
# DATA_CACHE; the tree (and any replay_running in it) is that job's, not a stale replay's
EXTRACT_LOCK="${DATA_CACHE%/}.lock"
if [[ -f "$EXTRACT_LOCK" ]] && ! flock -s -w "$MAX_WAIT_SECONDS" "$EXTRACT_LOCK" true; then
  echo "ERROR: cache-manager is still extracting into $DATA_CACHE after ${MAX_WAIT_SECONDS}s; not replaying over it"
  exit 1
fi

# Register interest in this cache directory
# This prevents other jobs from cleaning it up while we're waiting or using it
mkdir -p "$DATA_CACHE/consumers"
touch "$DATA_CACHE/consumers/${JOB_ID}"

# Prints "<inode> <owner>" of the lock, or nothing when there is none
lock_identity() {
  local inode owner
  inode=$(stat -c %i "$LOCK_FILE" 2>/dev/null) || return 0
  owner=$(cat "$LOCK_FILE" 2>/dev/null) || return 0
  echo "$inode $owner"
}

# Creates the lock holding our job id, exclusively (O_EXCL). When $1 is set, first removes
# the lock if it is still the one with that identity.
# Returns 0 when claimed, 1 when another job holds the lock, 2 when the guard is unusable.
claim_lock() {
  local expected_identity="${1:-}"
  (
    flock -x 9 || exit 2
    if [[ -n "$expected_identity" ]] && [[ "$(lock_identity)" == "$expected_identity" ]]; then
      rm -f "$LOCK_FILE"
    fi
    set -o noclobber
    # The owner id lets the CI after_script release only a lock this job took
    { echo "$JOB_ID" > "$LOCK_FILE"; } 2>/dev/null || exit 1
  ) 9>>"$CLAIM_GUARD" || return $?
}

release_own_lock() {
  if [[ "$(cat "$LOCK_FILE" 2>/dev/null)" == "$JOB_ID" ]]; then
    rm -f "$LOCK_FILE"
  fi
}

WAITED_ON=""
while true; do
  CURRENT=$(lock_identity)
  if [[ -z "$CURRENT" ]]; then
    TAKEOVER=""
  else
    if [[ "$CURRENT" != "$WAITED_ON" ]]; then
      WAITED_ON="$CURRENT"
      WAITED=0
    fi
    # Check for stale lock (older than 1 hour - matches MAX_LOCK_WAIT default)
    LOCK_AGE=$(($(date +%s) - $(stat -c %Y "$LOCK_FILE" 2>/dev/null || date +%s)))
    if [[ $LOCK_AGE -gt 3600 ]]; then
      echo "WARNING: Stale lock file detected (age: ${LOCK_AGE}s > 3600s, owner ${CURRENT#* }). Taking it over..."
      TAKEOVER="$CURRENT"
    elif [[ $WAITED -ge $MAX_WAIT_SECONDS ]]; then
      echo "ERROR: Timeout waiting for lock file after ${WAITED}s. Lock file age: ${LOCK_AGE}s"
      echo "Taking over potentially stale lock of ${CURRENT#* }..."
      TAKEOVER="$CURRENT"
    else
      echo "Another replay is running in $DATA_CACHE. Waiting... (waited ${WAITED}s, lock age ${LOCK_AGE}s, max wait ${MAX_WAIT_SECONDS}s)"
      sleep "$WAIT_INTERVAL"
      WAITED=$((WAITED + WAIT_INTERVAL))
      continue
    fi
  fi

  claim_status=0
  claim_lock "$TAKEOVER" || claim_status=$?
  if [[ $claim_status -ne 0 ]]; then
    if [[ $claim_status -ne 1 ]]; then
      echo "ERROR: Cannot take the replay claim guard $CLAIM_GUARD; not replaying into $DATA_CACHE"
      exit 1
    fi
    echo "Another job claimed $LOCK_FILE first ($(cat "$LOCK_FILE" 2>/dev/null || true)); waiting for it"
    continue
  fi

  # Another job's replay may have completed between the wait and the claim
  if [[ -f "$DATA_CACHE/datadir/status" ]]; then
    echo "Previous replay exit code"
    status=$(cat "$DATA_CACHE/datadir/status")
    echo "$status"
    if [ "$status" -eq 0 ]; then
        echo "Previous replay datadir is valid, exiting"
        release_own_lock
        # Touch our marker to show we're actively using the data
        touch "$DATA_CACHE/consumers/${JOB_ID}"
        exit 0
    fi
  fi
  break
done

echo "Didn't find valid previous replay, performing fresh replay"
ls "$DATA_CACHE" -lath 2>/dev/null || true
ls "$DATA_CACHE/datadir" -lath 2>/dev/null || true

if [[ "$(cat "$LOCK_FILE" 2>/dev/null)" != "$JOB_ID" ]]; then
  echo "ERROR: $LOCK_FILE was taken over by $(cat "$LOCK_FILE" 2>/dev/null || echo nobody); not removing its datadir"
  exit 1
fi

# Use rm without sudo - sudo fails on NFS due to root_squash
rm "$DATA_CACHE/datadir" -rf || sudo rm "$DATA_CACHE/datadir" -rf || true
rm "$DATA_CACHE/shm_dir" -rf || sudo rm "$DATA_CACHE/shm_dir" -rf || true

# Fetch prepare_data_and_shm_dir.sh from common-ci-configuration
PREPARE_SCRIPT="/tmp/prepare_data_and_shm_dir.sh"
echo "Fetching prepare_data_and_shm_dir.sh from common-ci-configuration (ref: $COMMON_CI_REF)"
curl -fsSL "https://gitlab.syncad.com/hive/common-ci-configuration/-/raw/${COMMON_CI_REF}/scripts/prepare_data_and_shm_dir.sh" -o "$PREPARE_SCRIPT"
chmod +x "$PREPARE_SCRIPT"

echo "Preparing datadir and shm_dir in location ${DATA_CACHE}"
"$PREPARE_SCRIPT" --data-base-dir="$DATA_CACHE" \
    --block-log-source-dir="$BLOCK_LOG_SOURCE_DIR" \
    --config-ini-source="$CONFIG_INI_SOURCE"

echo "Attempting to perform replay using image ${IMG}..."

# Build docker volume arguments
DOCKER_VOLUMES=(
    --docker-option=--volume="$DATA_CACHE":"$DATA_CACHE"
)

# Mount block_log source directory if specified (needed for symlinks to work in container)
if [[ -n "$BLOCK_LOG_SOURCE_DIR" ]] && [[ -d "$BLOCK_LOG_SOURCE_DIR" ]]; then
    DOCKER_VOLUMES+=(--docker-option=--volume="$BLOCK_LOG_SOURCE_DIR":"$BLOCK_LOG_SOURCE_DIR":ro)
    echo "Mounting block_log source directory: $BLOCK_LOG_SOURCE_DIR (read-only)"
fi

"$RUN_SCRIPT" --name=hived_instance \
    --detach \
    "${DOCKER_VOLUMES[@]}" \
    --data-dir="$DATA_CACHE/datadir" \
    --shared-file-dir="$DATA_CACHE/shm_dir" \
    --docker-option=--env=HIVED_UID="${HIVED_UID:-1000}" \
    --docker-option=--env=HAF_CI_MODE="${HAF_CI_MODE:-0}" \
    --docker-option=--env=SHUTDOWN_VACUUM_ANALYZE=true \
    "$IMG" --replay-blockchain --stop-at-block="$STOP_AT_BLOCK" --exit-before-sync

echo "Logs from container hived_instance:"
docker logs -f hived_instance &

status=$(docker wait hived_instance)

echo "HIVED_UID=${HIVED_UID:-1000}" > "$DATA_CACHE/datadir/hived_uid.env"
echo "$status" > "$DATA_CACHE/datadir/status"

# NOTE: Do NOT remove replay_running here - the CI template's after_script handles it
# AFTER cache-manager.sh has finished creating the cache. Removing it here creates a
# race condition where concurrent jobs can start tar operations on the same directory.

exit "$status"
