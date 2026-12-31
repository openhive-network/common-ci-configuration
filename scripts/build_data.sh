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
#   MAX_LOCK_WAIT                   Max seconds to wait for another job's replay or extraction in
#                                   the data cache, then exit 1 (default: 3600)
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
    echo "  MAX_LOCK_WAIT                 Max seconds to wait for another job's lock, then fail (default: 3600)"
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

# Two locks keep other jobs out of DATA_CACHE (docs/cache-manager.md, "Replay and extraction
# locks"). Always in this order, and replay_running is never waited for while holding the first:
#   1. DATA_CACHE.lock (flock): held by cache-manager get while it extracts and by this script
#      while it inspects, deletes and replays; the kernel drops it when the holder dies.
#   2. replay_running (file, holds the owner's job id): from the claim until the owner's CI
#      after_script, so it also covers the cache-manager put after this script.
MAX_WAIT_SECONDS=${MAX_LOCK_WAIT:-3600}  # Default 60 minutes
WAIT_INTERVAL=${LOCK_WAIT_INTERVAL:-60}
STALE_REPLAY_SECONDS=3600  # cache-manager.sh uses the same age
LOCK_FILE="$DATA_CACHE/replay_running"
JOB_ID="${CI_JOB_ID:-$$}"
TREE_LOCK="${DATA_CACHE%/}.lock"
# replay_running is created only while holding this guard, so a check of the lock and the
# claim (or a stale removal and the claim) cannot interleave with the claim of a job whose
# build_data.sh does not take DATA_CACHE.lock.
# Both flock files live beside DATA_CACHE, so they never enter cache tars, and are never
# removed: a removed and recreated flock file would let two jobs hold "the" lock at once.
CLAIM_GUARD="${DATA_CACHE%/}.replay_claim"

CLAIM_BUSY=3

# Jobs of other uids open these files too, whatever the umask of the job that creates them
mkdir -p "$(dirname "$TREE_LOCK")"
for flock_file in "$TREE_LOCK" "$CLAIM_GUARD"; do
  [[ -e "$flock_file" ]] || (umask 000 && : >> "$flock_file")
done
if [[ -w "$TREE_LOCK" ]]; then
  exec 8>>"$TREE_LOCK"
else
  exec 8<"$TREE_LOCK"
fi

# Register interest in this cache directory
# This prevents other jobs from cleaning it up while we're waiting or using it
register_consumer() {
  mkdir -p "$DATA_CACHE/consumers" && touch "$DATA_CACHE/consumers/${JOB_ID}"
}

lock_tree() {
  flock -n -x 8 && return 0
  echo "Waiting up to ${MAX_WAIT_SECONDS}s for $TREE_LOCK: cache-manager is extracting into $DATA_CACHE or another job is replaying there"
  if ! flock -x -w "$MAX_WAIT_SECONDS" 8; then
    echo "ERROR: cache-manager is still extracting into $DATA_CACHE, or a replay is still running there, after ${MAX_WAIT_SECONDS}s; not replaying over it"
    return 1
  fi
  echo "The extraction or replay in $DATA_CACHE has ended"
}

# Prints "<inode> <owner>" of the lock, or nothing when there is none
lock_identity() {
  local inode owner
  inode=$(stat -c %i "$LOCK_FILE" 2>/dev/null) || return 0
  owner=$(cat "$LOCK_FILE" 2>/dev/null) || return 0
  echo "$inode $owner"
}

# Creates the lock holding our job id, exclusively (O_EXCL), after removing a stale one.
# Returns 0 when claimed, CLAIM_BUSY when another job holds the lock, any other status when
# the guard or the lock cannot be written.
claim_lock() {
  (
    flock -x 9 || exit 2
    lock_age=$(($(date +%s) - $(stat -c %Y "$LOCK_FILE" 2>/dev/null || date +%s)))
    if [[ $lock_age -gt $STALE_REPLAY_SECONDS ]]; then
      echo "WARNING: Stale lock file detected (age: ${lock_age}s > ${STALE_REPLAY_SECONDS}s, owner $(cat "$LOCK_FILE" 2>/dev/null || true)). Taking it over..."
      rm -f "$LOCK_FILE"
    fi
    set -o noclobber
    # The owner id lets the CI after_script release only a lock this job took
    { echo "$JOB_ID" > "$LOCK_FILE"; } 2>/dev/null && exit 0
    [[ -e "$LOCK_FILE" ]] && exit "$CLAIM_BUSY"
    exit 2
  ) 9>>"$CLAIM_GUARD" || return $?
}

own_lock() {
  [[ "$(cat "$LOCK_FILE" 2>/dev/null)" == "$JOB_ID" ]]
}

# A cache tar can place datadir/status long before the rest of the tree, so the status of an
# extraction that was interrupted says nothing
is_interrupted_extraction() {
  [[ -e "$DATA_CACHE/.extraction_started" ]] && [[ ! -e "$DATA_CACHE/.extraction_complete" ]]
}

# May collide with an extraction that is just replacing the tree; repeated under the lock below
register_consumer || echo "Could not register as a consumer of $DATA_CACHE yet"

WAITED=0
WAITED_ON=""
while true; do
  lock_tree || exit 1
  # The extraction of an older cache-manager removed the marker with the tree
  register_consumer

  claim_status=0
  claim_lock || claim_status=$?
  if [[ $claim_status -eq 0 ]]; then
    break
  fi
  if [[ $claim_status -ne $CLAIM_BUSY ]]; then
    echo "ERROR: Cannot claim $LOCK_FILE (guard $CLAIM_GUARD); not replaying into $DATA_CACHE"
    exit 1
  fi

  # The owner's job is still replaying (an older build_data.sh) or storing the tree
  flock -u 8
  CURRENT=$(lock_identity)
  if [[ "$CURRENT" != "$WAITED_ON" ]]; then
    WAITED_ON="$CURRENT"
    WAITED=0
  fi
  if [[ $WAITED -gt $MAX_WAIT_SECONDS ]]; then
    echo "ERROR: Timeout after ${WAITED}s waiting for $LOCK_FILE of job ${CURRENT#* }; not replaying over its tree"
    exit 1
  fi
  echo "Another job (${CURRENT#* }) holds the replay lock of $DATA_CACHE. Waiting... (waited ${WAITED}s, max wait ${MAX_WAIT_SECONDS}s)"
  sleep "$WAIT_INTERVAL"
  WAITED=$((WAITED + WAIT_INTERVAL))
done

# Another job's replay or extraction may have completed while we waited
if [[ -f "$DATA_CACHE/datadir/status" ]] && ! is_interrupted_extraction; then
  echo "Previous replay exit code"
  status=$(cat "$DATA_CACHE/datadir/status")
  echo "$status"
  if [ "$status" -eq 0 ]; then
      echo "Previous replay datadir is valid, exiting"
      if own_lock; then rm -f "$LOCK_FILE"; fi
      # Touch our marker to show we're actively using the data
      touch "$DATA_CACHE/consumers/${JOB_ID}"
      exit 0
  fi
fi

echo "Didn't find valid previous replay, performing fresh replay"
ls "$DATA_CACHE" -lath 2>/dev/null || true
ls "$DATA_CACHE/datadir" -lath 2>/dev/null || true

if ! own_lock; then
  echo "ERROR: $LOCK_FILE was taken over by $(cat "$LOCK_FILE" 2>/dev/null || echo nobody); not removing its datadir"
  exit 1
fi

# The markers describe the extraction being deleted, not the replay. The started marker goes
# last: until then it keeps a half-deleted extraction from passing for a finished replay.
rm -f "$DATA_CACHE/.extraction_complete"
# Use rm without sudo - sudo fails on NFS due to root_squash
rm "$DATA_CACHE/datadir" -rf || sudo rm "$DATA_CACHE/datadir" -rf || true
rm "$DATA_CACHE/shm_dir" -rf || sudo rm "$DATA_CACHE/shm_dir" -rf || true
rm -f "$DATA_CACHE/.extraction_started"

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

# Nothing that may outlive this script inherits DATA_CACHE.lock (8>&-), or it would stay held
"$RUN_SCRIPT" --name=hived_instance \
    --detach \
    "${DOCKER_VOLUMES[@]}" \
    --data-dir="$DATA_CACHE/datadir" \
    --shared-file-dir="$DATA_CACHE/shm_dir" \
    --docker-option=--env=HIVED_UID="${HIVED_UID:-1000}" \
    --docker-option=--env=HAF_CI_MODE="${HAF_CI_MODE:-0}" \
    --docker-option=--env=SHUTDOWN_VACUUM_ANALYZE=true \
    "$IMG" --replay-blockchain --stop-at-block="$STOP_AT_BLOCK" --exit-before-sync 8>&-

echo "Logs from container hived_instance:"
docker logs -f hived_instance 8>&- &

status=$(docker wait hived_instance)

echo "HIVED_UID=${HIVED_UID:-1000}" > "$DATA_CACHE/datadir/hived_uid.env"
echo "$status" > "$DATA_CACHE/datadir/status"

# The job stores the tree next; count the lock's age from here, not from the start of the replay
if own_lock; then touch "$LOCK_FILE"; fi

# NOTE: Do NOT remove replay_running here - the CI template's after_script handles it
# AFTER cache-manager.sh has finished creating the cache. Removing it here creates a
# race condition where concurrent jobs can start tar operations on the same directory.

exit "$status"
