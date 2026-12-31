# cache-manager.sh

Centralized CI cache manager with NFS backing for cross-builder cache sharing.

## Overview

The cache-manager provides a shared caching layer for CI jobs across multiple build servers. Each runner trust tier (`docs/runner-trust.md`) has its own store, reached by its jobs at `/nfs/ci-cache` (over NFS on builders that do not hold it), with local caching for performance and LRU eviction for space management.

**Primary use cases:**
- HAF replay data caching (PostgreSQL data directories)
- Hive replay data caching
- Downstream project caches (hivemind, balance_tracker, etc.)

**Storage format:** All caches are stored as tar archives (`<key>.tar`) for consistent behavior and optimal NFS performance.

## Architecture

There are two stores, one per runner trust tier, and they never share tars. Trusted jobs run on protected refs and may publish what they build; untrusted jobs run code from any branch or fork. A tar an untrusted job wrote must never be extracted by a trusted job, so the trusted tier keeps its own store (separate since the 2026-12-03 trust split), and a trusted cache miss is a replay, not a fetch from the untrusted store.

```
 UNTRUSTED TIER                                      TRUSTED TIER
┌──────────────────────────────────────────┐       ┌──────────────────────────────────────────┐
│ hive-builder-9 (store host, NFS server)  │       │ hive-builder-8 (store host, runners      │
│ /storage1/ci-cache/                      │       │   208 and 209, tag `trusted`)            │
│   ↑ symlink: /nfs/ci-cache               │       │ /storage1/ci-cache-trusted/              │
│   (bind mount in job containers)         │       │   ↑ runner bind mount: /nfs/ci-cache     │
│   ├── .shared_cache_root  (marker)       │       │   ├── .shared_cache_root  (marker)       │
│   ├── .lru/   (777) index, global_lock   │       │   ├── .lru/   (777) index, global_lock   │
│   ├── hive/<commit-sha>.tar              │       │   ├── hive/<commit-sha>.tar              │
│   └── haf/<commit-sha>.tar               │       │   └── haf/<commit-sha>.tar               │
└──────────────────────────────────────────┘       └──────────────────────────────────────────┘
          │ NFS export                                     no export: no other trusted
          ▼                                                builder today
┌──────────────────────────────────────────┐
│ hive-builder-10 (NFS client)             │
│ /nfs/ci-cache/   (automounted NFS)       │
│ /cache/          (local SSD)             │
│   └── haf_<sha>.tar                      │
└──────────────────────────────────────────┘
```

| Store | Host | Builders | How jobs reach `/nfs/ci-cache` |
|-------|------|----------|-------------------------------|
| untrusted | hive-builder-9, `/storage1/ci-cache` | hive-builder-9, hive-builder-10 | builder-9: symlink to the store (bind mount inside job containers); builder-10: NFS automount of builder-9's export |
| trusted | hive-builder-8, `/storage1/ci-cache-trusted` | hive-builder-8 | bind mount of the store, set in the runner config of runners 208 and 209 |

**One marked store per trust tier.** Each tier has exactly one store, and only its root carries `.shared_cache_root`. A builder in a tier either reaches that tier's store at `/nfs/ci-cache` or is given no `/nfs/ci-cache` at all; its jobs then cache in `/cache` only (`NFS not available, cached locally only`). A builder never grows a store of its own. A second trusted builder joins by mounting hive-builder-8's `/storage1/ci-cache-trusted` (e.g. exported over NFS from hive-builder-8, as builder-9 exports the untrusted store) at `/nfs/ci-cache`; it never mounts the untrusted store, and an untrusted builder never mounts the trusted one.

### Immutable Local Cache

Local caches are stored as tar files, not directories. This ensures:
- **Immutability**: Jobs cannot accidentally corrupt the cache by modifying extracted files
- **Clean extraction**: Each job gets a pristine copy of the data
- **Predictable behavior**: No risk of state leaking between jobs

### NFS Host vs NFS Client

The script automatically detects whether it's running on the host that holds its tier's store (logged as the "NFS host") or on an NFS client:

- **NFS Host** (hive-builder-9 for the untrusted store, hive-builder-8 for the trusted one): `/nfs/ci-cache` is local storage, a symlink to it or, inside a job container, a bind mount of it. No network I/O for cache operations, and no separate `/cache` copy.
- **NFS Clients** (hive-builder-10): `/nfs/ci-cache` is an NFS mount point. Cache reads/writes go over the network.

Any `/nfs/ci-cache` that is local storage rather than an NFS mount is taken for the store's host. A stray local directory there (a leftover mountpoint, or a store a builder grew by mistake) would look the same, and its jobs would store and find tars no other builder of the tier sees. To tell the two apart, each tier's store carries the marker file `.shared_cache_root`; `get` and `put` on local storage without it print a `[cache-manager] WARNING: ... caches stored here are NOT shared with other builders` line (shown even with `CACHE_QUIET=true`). Both stores carry the marker, so neither tier's jobs print it. Create the marker on each store's host (see "Cache root ownership"); a builder that does not reach its tier's store gets no `/nfs/ci-cache` (see "One marked store per trust tier" above).

### Cache root ownership

Jobs run as uid 1000 (`syncad` on the host) or root, and neither may need to create files in the cache root itself: the LRU index and its lock live in `.lru/`, which `put` and `get` create world-writable (777) when the root allows it. If the root is not writable by the job user and `.lru/` does not exist, every LRU update fails with `[cache-manager] ERROR: LRU index not updated for <type>/<key>: /nfs/ci-cache/.lru must exist and be world-writable ...` and `put` exits 3 (see `put`). Cache type directories (`haf/`, `hive/`, ...) are created 777 the same way; a new cache type needs a writable root too.

One-time operator setup, as root, on each store's host. Both roots are `syncad:users 755` with a world-writable `.lru/` and the marker.

On hive-builder-9 (untrusted store, NFS server):

```bash
chown syncad:users /storage1/ci-cache        # or: chmod 1777 /storage1/ci-cache
install -d -m 777 /storage1/ci-cache/.lru
touch /storage1/ci-cache/.shared_cache_root
```

On hive-builder-8 (trusted store, bind-mounted by runners 208 and 209):

```bash
chown syncad:users /storage1/ci-cache-trusted        # or: chmod 1777 /storage1/ci-cache-trusted
install -d -m 777 /storage1/ci-cache-trusted/.lru
touch /storage1/ci-cache-trusted/.shared_cache_root
```

A builder that mounts a store (an NFS client) needs no setup in it.

`.lru_index` and `.global_lock` in the root are the pre-`.lru/` locations and are no longer read; tars indexed only there are evicted by mtime as orphans.

Both NFS host and clients use the same tar archive format for consistency. On a store's host, tar operations are local I/O (fast), while on clients they go over the network.

## Commands

### get

```bash
cache-manager.sh get <cache-type> <cache-key> <local-dest>
```

Retrieves a cache entry. Search order:
1. Local tar cache (`/cache/<type>_<key>.tar`)
2. NFS tar archive (`/nfs/ci-cache/<type>/<key>.tar`)

**Always extracts fresh**: Even on local cache hit, the tar is extracted to `<local-dest>`. This ensures jobs get pristine data and cannot corrupt the cache.

On NFS cache hit, the tar is also copied to local cache for future use on the same builder.

**Locking:** Extraction holds an exclusive lock on `<local-dest>.lock` from the check for an existing extraction through the tar, the post-extraction fixes and the `.extraction_complete` marker. A second job extracting the same cache on the builder waits for it (up to `CACHE_EXTRACT_LOCK_TIMEOUT`, default 3600 s, sized for a full multi-GB HAF extraction) and then reuses the result ("Cache already extracted by another job"). If the wait times out, `get` re-checks for the completion marker before giving up. `get` also waits, within the same timeout, while another job replays in `<local-dest>` or stores the result, see [Replay and extraction locks](#replay-and-extraction-locks).

**Exit status:** `0` the cache is ready at `<local-dest>`; `2` another job's extraction into `<local-dest>`, or its replay there, was still running when the wait timed out. That is not a miss: the caller must not rebuild (replay) into `<local-dest>`, since that deletes the other job's tree. Any other non-zero status is a miss or a failure.

**Stale and failed extractions:** a `<local-dest>` with a `datadir/` but no completion marker (an interrupted extraction or an ended replay, possibly with subdirectories owned by another uid) is emptied before extracting; only `consumers/`, the markers of jobs waiting for the tree, is kept. When tar fails, `get` logs the job uid and the owner and mode of the first path tar reported (or its nearest inspectable ancestor), and removes the partial tree under the lock.

An extraction writes `.extraction_started` before the tar and removes it after the completion marker, so a tree still carrying it was left by an interrupted extraction.

On success `get` registers the job in `<local-dest>/consumers/`, see [Readers and cleanup](#readers-and-cleanup).

### check-local

```bash
cache-manager.sh check-local <local-dest>
```

Tells whether `<local-dest>` already holds a usable tree, so the caller can skip `get`. Exits `0` when `datadir/status` is `0` and the tree is either a complete extraction (`.extraction_complete` present) or a finished replay (no `.extraction_started` either: `build_data.sh` writes `status` only after the replay ends and never removes a datadir whose status is `0`). The test runs under a shared lock on `<local-dest>.lock`, taken without waiting: while another job's `get` holds it exclusively, or another job's `replay_running` is there, `check-local` exits `1` at once, and the caller's `get` then waits for that job and reuses its tree (or exits `2`). On a hit it registers the job as a reader (see [Readers and cleanup](#readers-and-cleanup)). A `datadir/status` of `0` alone is not enough, since a cache tar can place it long before the rest of the datadir. The `prepare_haf_data`/`prepare_hived_data` templates run it as their step 1. `.haf_app_fetch_haf_cache` runs it before `get` too.

### register

```bash
cache-manager.sh register <local-dest>
```

Registers the job as a reader of a tree it validates and reads without `get` or `check-local`, as `haf-app-tools/scripts/copy_datadir.sh` does. Exits `1` when there is no `datadir/` or the job could not be registered.

### finish-replay

```bash
cache-manager.sh finish-replay <cache-type> <local-source>
```

Run by the job that replayed `<local-source>`, after its `put` stored the tree (exit `0` or `3`) and before its `after_script` releases `replay_running`. Applies the fixes an extraction applies (block_log links, relative `pg_tblspc` links, `pgdata` mode and owner) and writes `.extraction_complete`, so that the next `get` reuses the tree instead of extracting over it. It does so only while the job's own `replay_running`, no older than 3600 s, keeps readers out; for any other tree it changes nothing and exits `0`. When a fix fails it writes no marker and exits `1`, and the next `get` extracts the tar over the tree.

### cleanup-tree

```bash
cache-manager.sh cleanup-tree <cache-type> <cache-key> <local-dest>
```

Deletes an extracted or replayed tree whose local tar (`/cache/<type>_<key>.tar`) exists, unless another job uses it, see [Readers and cleanup](#readers-and-cleanup). Skipping is not an error (exit `0`); the log says why. The `after_script` of the `prepare_*_data` templates runs it.

### put

```bash
cache-manager.sh put <cache-type> <cache-key> <local-source>
```

Stores a cache entry to NFS as a tar archive.

**Locking:** Uses exclusive lock (`flock -x`) to prevent concurrent writes.

**Behavior:**
1. Creates local tar first (always succeeds if disk space available); an existing local tar is reused
2. Pushes local tar to NFS (if available), also when the local tar already existed (an earlier push failed)
3. If NFS unavailable or push fails, local cache still exists

**Exit status:** `0` stored or already present; `3` the tar was stored but the LRU index could not be updated (`[cache-manager] ERROR: LRU index not updated ...` says why, see "Cache root ownership"); any other non-zero value: not stored or not pushed to NFS. The `prepare_*_data` templates print `WARNING: cache-manager put exited <n> ...` and continue on any failure; `.haf_app_sync_save_cache` warns on `3` and fails on the others.

This "local-first" approach ensures the builder always has a local cache after PUT, avoiding NFS fetch if the next job lands on the same builder.

**Optimizations:**
- Skips if cache already exists on NFS (but ensures local copy exists)
- Uses atomic rename (`.tmp` → `.tar`) to prevent partial writes
- Excludes `datadir/blockchain` from hive/haf caches (jobs use local block_log mount)
- Leaves the `pgdata` mode of a complete tree alone when its tar already exists: `get` hands such a tree to other jobs as it is
- Excludes per-run state from every cache: `replay_running` (extracted with its original mtime it would look like a stale replay lock to `build_data.sh`), `consumers/`, `.extraction_complete` and `.extraction_started`. `get` does not extract a `replay_running` that older tars still carry.

### cleanup

```bash
cache-manager.sh cleanup <cache-type> [--max-size-gb N] [--max-age-days N]
```

Removes old caches from NFS using LRU eviction. Triggered automatically when cache reaches 90% capacity.

### cleanup-local

```bash
cache-manager.sh cleanup-local [--max-size-gb N]
```

Removes oldest tar files from local cache (`/cache/`) when size exceeds the limit. Triggered automatically by `_maybe_cleanup()` when local cache reaches 90% of `CACHE_LOCAL_MAX_GB`.

### cleanup-orphans

```bash
cache-manager.sh cleanup-orphans [--max-age-days N] [--dry-run]
```

Removes orphaned directories from local cache. Orphans are extracted cache directories without corresponding `.tar` files - these accumulate when CI jobs fail or are canceled before cleanup runs.

**Options:**
- `--max-age-days N`: Only remove directories older than N days (default: 7)
- `--dry-run`: Show what would be removed without actually deleting

**Example:**
```bash
# Preview what would be cleaned up
cache-manager.sh cleanup-orphans --dry-run --max-age-days 3

# Actually clean up orphans older than 4 days
cache-manager.sh cleanup-orphans --max-age-days 4
```

**What it skips:**
- Directories with corresponding `.tar` files (valid extracted caches)
- Known non-cache directories: `blockchain`, `block_log_5m`, `logs`, `tmp`, dotfiles
- Directories on NFS that have matching tar files

**Automatic cleanup:** Also triggered by `_maybe_cleanup()` with a 3-day threshold when local cache exceeds 90% capacity.

**Cron job:** A daily cron job runs at 3:00 AM on all builders:
```bash
# /etc/cron.d/cache-orphan-cleanup
0 3 * * * root /usr/local/bin/cache-manager.sh cleanup-orphans --max-age-days 4 >> /var/log/cache-orphan-cleanup.log 2>&1
```

### list / status

```bash
cache-manager.sh list [cache-type]
cache-manager.sh status
```

Display cache contents and overall status.

### is-fast-builder

```bash
cache-manager.sh is-fast-builder
```

Returns 0 if running on a fast builder (AMD 5950/5900/EPYC). Used for job scheduling decisions.

## Locking Mechanism

### Lock Types

| Lock | File | Mode | Purpose |
|------|------|------|---------|
| Tar lock | `<cache>.tar.lock` | Exclusive (`-x`) for PUT, Shared (`-s`) for GET | Serialize tar archive access |
| Global lock | `.lru/global_lock` | Exclusive | LRU index (`.lru/index`) updates |
| Destination lock | `<local-dest>.lock` | Exclusive for `get`, `put --copy-from`, `finish-replay` and `build_data.sh`; Exclusive, without waiting, for `cleanup-tree`; Shared for `register` and, without waiting, `check-local` | One writer in the extracted tree |

### Replay and extraction locks

`scripts/build_data.sh` replays into the same directory (`DATA_CACHE`) that `get` extracts into. Two locks keep them apart, and jobs of different projects share both:

| Lock | Kind | Held |
|------|------|------|
| `DATA_CACHE.lock` | flock, beside the tree | by `get` for the whole extraction; by `build_data.sh` from before it inspects the tree until it exits, so through the replay; by `finish-replay` and `cleanup-tree` while they change or delete the tree. The kernel releases it when the holder dies. |
| `DATA_CACHE/replay_running` | file holding the owner's job id | from the claim in `build_data.sh` until the job's `after_script` removes it, so also while `put` stores the tree. Older than 3600 s it counts as left by a dead job; its age restarts when the replay ends. |

**Lock order:**

1. Take `DATA_CACHE.lock`.
2. While holding it, look at `replay_running`. `build_data.sh` creates it under the short-lived guard `DATA_CACHE.replay_claim`, which also serializes it with older versions of the script.
3. If another job owns `replay_running`, release `DATA_CACHE.lock`, sleep, and start again at 1. Never wait for `replay_running` while holding `DATA_CACHE.lock`: that would keep its owner from taking it.

**What each side does after waiting:**

- `build_data.sh` reuses a tree whose `datadir/status` is `0`, unless it is an interrupted extraction (`.extraction_started` without `.extraction_complete`). Otherwise it deletes the tree, with both markers, and replays.
- `get` reuses a complete extraction, and a replay its job marked with `finish-replay`. It re-extracts over the tree of any other ended replay (its `put` or a fix failed, or its job ran no `finish-replay`) once `replay_running` is released, as that tree has no completion marker. It never applies the fixes itself: other jobs may already be reading the tree. While it waits for `replay_running` it registers in `consumers/`, so the replaying job does not clean the directory up.

**Timeouts are errors.** `build_data.sh` exits 1 when it has waited `MAX_LOCK_WAIT` (default 3600 s) for one holder of either lock, and `get` exits 2 after `CACHE_EXTRACT_LOCK_TIMEOUT` in total. Neither deletes the tree. A dead job's `replay_running` is taken over by age only. `get` waits through a whole replay, so do not set its timeout below the duration of one.

**Lock files are never removed** (`DATA_CACHE.lock`, `DATA_CACHE.replay_claim`): a job may have the file open and be about to lock it, and a recreated file would let two jobs hold the lock at once. The stale lock handling below does not apply to them.

**Older versions:** jobs whose `COMMON_CI_REF` pins an older version share the directory too. A current job waits for them, as they use the same locks, but it cannot protect a tree from them:

- An older `build_data.sh` looks at `DATA_CACHE.lock` once, before it waits for `replay_running`, or not at all. It can delete a tree being extracted.
- An older `get` honours `DATA_CACHE.lock`, so it waits during a current replay, but it ignores `replay_running` and can delete the tree while the replaying job is still storing it.

- An older `get`, `build_data.sh` or `copy_datadir.sh` does not register every reader, and an older prepare template cleans up without the lock.

### Readers and cleanup

No lock is held while a job reads a tree, so readers register instead: `DATA_CACHE/consumers/<job id>`. `get` (while it waits for a replay, and again on success), a `check-local` hit, `register` and `build_data.sh` create the marker under `DATA_CACHE.lock`. A job that cannot create it logs a warning and goes on unprotected.

`cleanup-tree` takes `DATA_CACHE.lock` without waiting and, under that one hold, looks at `replay_running` and `consumers/` and deletes the tree. It skips the tree when the lock is held, another job owns a `replay_running` that is not stale, or a marker still counts. A marker ends when:

- its job's `after_script` removes it (the prepare templates only), or
- it is 4 h old. This is the only end of a marker its job did not remove: `cleanup-tree` does not ask GitLab whether the job has ended, as a job token cannot be relied on to read job statuses. Such a marker can keep a tree on the builder's disk for up to 4 h after its job.

A tree kept for its readers is deleted by a later prepare job of the same commit, or by `cleanup-orphans` once nobody has registered in it for the age limit.

`get` replaces an unmarked tree without looking at `consumers/`.

### Lock Holder Info

When acquiring a lock, the script writes debug info to `<lockfile>.info`:

```
hostname=hive-builder-8
pid=12345
started=2025-01-15T10:30:00+00:00
job_id=1234567
pipeline_id=98765
```

This helps diagnose stale locks.

### flock Requirements

**util-linux is required.** BusyBox flock does not work with NFS - it returns "Bad file descriptor" when locking NFS files.

The script checks for proper flock support at startup and fails with a clear error if BusyBox flock is detected:

```
[cache-manager] ERROR: BusyBox flock detected - this does not work with NFS!
[cache-manager] ERROR: Install util-linux package: apk add util-linux (Alpine)
```

The `docker-builder` and `docker-dind` images already include util-linux.

## Handling Failures and Canceled Jobs

### Stale Lock Detection

Jobs can be canceled mid-operation, leaving lock files behind. The script handles this for the NFS tar locks (never for `<local-dest>.lock`, see [Replay and extraction locks](#replay-and-extraction-locks)):

1. **Age check:** Lock files older than `CACHE_STALE_LOCK_MINUTES` (default: 10) are considered potentially stale

2. **Active lock check:** Tests if the lock is actually held:
   ```bash
   flock -n "$lockfile" -c "true"  # Returns 0 if NOT held
   ```

3. **Stale lock cleanup:**
   - If lock file is old AND not actively held: silently remove it
   - If lock file is old AND still held: log warning with holder info, then break it

```bash
_check_stale_lock() {
    # Lock older than threshold?
    if [[ $lock_age_minutes -lt $stale_minutes ]]; then
        return 1  # Not stale
    fi

    # Lock actually held?
    if flock -n "$lockfile" -c "true"; then
        rm -f "$lockfile"  # Just a leftover file
        return 0
    fi

    # Held but ancient - break it
    _log "Breaking stale lock (${lock_age_minutes} min old)"
    rm -f "$lockfile" "${lockfile}.info"
    return 0
}
```

### Incomplete Cache Entries

**PUT operations use atomic rename:**

```bash
tar cf '$NFS_TAR_FILE.tmp' -C '$local_source' .
mv '$NFS_TAR_FILE.tmp' '$NFS_TAR_FILE'  # Atomic on POSIX
```

If a job is canceled during tar creation:
- The `.tmp` file remains (incomplete)
- The final `.tar` file doesn't exist
- Next job sees cache miss and creates a fresh cache
- Old `.tmp` files can be cleaned up manually or by periodic maintenance

**Double-check after lock acquisition:**

```bash
# Inside locked section
if [[ -f '$NFS_TAR_FILE' ]]; then
    echo 'Cache was created while waiting for lock'
    exit 0
fi
```

This prevents duplicate work when multiple jobs race to create the same cache.

### Cleanup During Operations

The `cleanup` command skips entries that are currently locked:

```bash
if ! flock -n "$lock_file" -c "true"; then
    _log "Skipping $entry - currently locked"
    continue
fi
```

## PostgreSQL Data Handling

HAF caches contain PostgreSQL data directories which require special handling:

### Permission Management

PostgreSQL requires `pgdata` to be mode 700, owned by the postgres user (uid 105).

**Before caching (relax permissions):**
```bash
sudo chmod -R a+rX "$pgdata_path"  # Make readable for tar
```

**After extraction (restore permissions):**
```bash
sudo chmod 700 "$pgdata_path"
sudo chown -R 105:105 "$pgdata_path"
```

### Tablespace Symlink Handling

PostgreSQL creates absolute symlinks in `pg_tblspc/`:
```
pg_tblspc/16396 -> /home/hived/datadir/haf_db_store/tablespace
```

These break when data is extracted to a different location. The script converts them to relative paths:
```
pg_tblspc/16396 -> ../../tablespace
```

### WAL File Preservation

All WAL files are kept in the cache. Previously there was an attempt to exclude WAL files to save ~5.8GB, but this caused data corruption during PostgreSQL crash recovery.

## Configuration

| Variable | Default | Description |
|----------|---------|-------------|
| `CACHE_NFS_PATH` | `/nfs/ci-cache` | NFS mount point |
| `CACHE_LOCAL_PATH` | `/cache` | Local cache directory |
| `CACHE_MAX_SIZE_GB` | `2000` | Max total NFS cache size |
| `CACHE_MAX_AGE_DAYS` | `30` | Max cache age for eviction |
| `CACHE_LOCK_TIMEOUT` | `120` | Lock timeout in seconds for NFS and tar writes |
| `CACHE_EXTRACT_LOCK_TIMEOUT` | `3600` | Seconds `get` waits for another job's extraction or replay in the same destination |
| `CACHE_STALE_LOCK_MINUTES` | `10` | Break locks older than this |
| `CACHE_QUIET` | `false` | Suppress verbose output |

## CI Integration

### Required Tags

Jobs using the cache-manager should use:
```yaml
tags:
  - data-cache-storage  # Has /nfs/ci-cache mounted
  - fast                # AMD 5950 builders (faster replays)
  - $RUNNER_TRUST       # trusted/untrusted pool (docs/runner-trust.md)
```

### Example Usage

```yaml
prepare_haf_data:
  image: registry.gitlab.syncad.com/hive/common-ci-configuration/docker-builder
  script:
    - |
      # Try to get from cache
      if cache-manager.sh get haf "$HAF_COMMIT" /data; then
        echo "Cache hit!"
      else
        echo "Cache miss, running replay..."
        ./run-replay.sh /data
        cache-manager.sh put haf "$HAF_COMMIT" /data
      fi
```

## Troubleshooting

### Stuck Locks

Check lock holder info:
```bash
cat /nfs/ci-cache/haf/<key>.tar.lock.info
```

Manually break a lock:
```bash
rm -f /nfs/ci-cache/haf/<key>.tar.lock{,.info}
```

### NFS Performance

Tar archives are used instead of directories because writing a single large file to NFS is ~3x faster than many small files:
- `cp -a` 19GB/1844 files: 74s
- `tar` single archive: 25s

### Cache Miss When Expected Hit

1. Check if tar exists: `ls -la /nfs/ci-cache/<type>/<key>.tar`
2. Check lock status: `flock -n <lockfile> -c "echo unlocked" || echo "locked"`
3. Check NFS mount: `mountpoint /nfs/ci-cache`
4. Check the job ran in the tier whose store holds the tar: a trusted job never finds a tar an untrusted job stored, and the reverse (see "Architecture"). A `WARNING: ... NOT shared with other builders` line means the job's `/nfs/ci-cache` is not its tier's marked store and the tar went to that builder's own directory

### Incomplete Caches

Look for `.tmp` files:
```bash
find /nfs/ci-cache -name "*.tmp" -mmin +60
```

These are from interrupted PUT operations and can be safely removed.

### Local Cache Management

Local caches are stored as tar files in `/cache/`:
```bash
# List local caches
ls -la /cache/*.tar

# Remove stale local caches (older than 7 days)
find /cache -name "*.tar" -mtime +7 -delete
```

Local caches are automatically populated when fetching from NFS and persist across jobs on the same builder.

### Orphan Directories

Orphan directories accumulate when CI jobs extract caches but fail or are canceled before cleanup:
```bash
# Check for orphan directories (directories without .tar files)
cache-manager.sh cleanup-orphans --dry-run --max-age-days 3

# Clean up orphans
cache-manager.sh cleanup-orphans --max-age-days 3

# Check cleanup log
tail -f /var/log/cache-orphan-cleanup.log
```

Common orphan patterns:
- `haf_filtered_*` - HAF filtered replay jobs
- `replay_data_haf_*` - App sync jobs (btracker, hafbe, reptracker)
- `haf_<commit>` - HAF replay jobs that failed before tar creation

## Block Log Storage

Block logs are static, read-only data stored separately from the cache-manager system. They are used as input for replay operations.

### Storage Location

Each builder has block logs at `/storage1/blockchain/` (symlinked to `/blockchain/`):

```
/blockchain/
├── block_log_5m/           # 3.4G - 5 million blocks (mainnet)
│   ├── block_log
│   ├── block_log.artifacts
│   └── block_log_part.*
└── block_log_5m_mirrornet/ # 1.7G - 5 million blocks (mirrornet)
    ├── block_log
    └── block_log.artifacts
```

### Usage in CI

CI jobs reference these via variables defined in `.gitlab-ci.yml`:

```yaml
variables:
  BLOCK_LOG_SOURCE_DIR_5M: /blockchain/block_log_5m
  BLOCK_LOG_SOURCE_DIR_MIRRORNET_5M: /blockchain/block_log_5m_mirrornet
```

Jobs mount the block_log directory into containers for replay:

```yaml
script:
  - |
    docker run \
      -v $BLOCK_LOG_SOURCE_DIR_5M:/blockchain:ro \
      hived --replay
```

### Variable Names

`BLOCK_LOG_SOURCE_DIR` is the canonical name for "the directory holding the block_log a job should use":

| Consumer | Reads |
|----------|-------|
| `templates/haf_data_preparation.gitlab-ci.yml` (passed to `build_data.sh` / `prepare_data_and_shm_dir.sh` as `--block-log-source-dir`) | `BLOCK_LOG_SOURCE_DIR` |
| `haf-app-tools/scripts/copy_datadir.sh` (links block_log when the cache has none) | the first of `BLOCK_LOG_SOURCE_DIR`, `SHARED_BLOCK_LOG_DIR`, `/blockchain/block_log_5m` that holds `block_log*` files |
| `cache-manager.sh get` (links block_log into an extracted hive/haf cache with an empty `blockchain/`) | the first of `BLOCK_LOG_SOURCE_DIR`, `SHARED_BLOCK_LOG_DIR`, `/blockchain/block_log_5m` that holds `block_log*` files |

`SHARED_BLOCK_LOG_DIR` is the former name used by the container scripts. It is still read as a fallback so projects that set it keep working, but new configuration should set `BLOCK_LOG_SOURCE_DIR`; when both are set, `BLOCK_LOG_SOURCE_DIR` wins.

The two scripts that link block_log skip a variable whose directory holds no `block_log*` file and log that they skipped it, so a project variable of the same name meaning something else (hive sets `BLOCK_LOG_SOURCE_DIR: /cache/blockchain` for its mirrornet converter) does not shadow a working default.

`BLOCK_LOG_SOURCE_DIR_5M` (and `BLOCK_LOG_SOURCE_DIR_MIRRORNET_5M`) are a different thing: size-specific project variables that `templates/haf_app_testing.gitlab-ci.yml` reads directly and that projects typically pass on as `BLOCK_LOG_SOURCE_DIR: $BLOCK_LOG_SOURCE_DIR_5M`. They are unchanged.

### Why Block Logs Are Not Cached

Block logs are excluded from cache-manager for several reasons:

1. **Static data**: Block logs don't change - they're fixed test datasets
2. **Already local**: Every builder has a local copy, no NFS fetch needed
3. **Read-only mounts**: Jobs mount them read-only, preventing corruption
4. **Size efficiency**: The 5M block logs (3.4G) are small enough to store everywhere

The `put` command automatically excludes `datadir/blockchain` from HAF/hive caches since jobs use the local block_log mount instead of copying block data into each cache.

### Maintenance

Block logs are manually updated when new test data is needed. No automatic cleanup is required since they're static.

```bash
# Check block_log on a builder
ls -la /blockchain/block_log_5m/

# Verify all builders have consistent data
for i in 5 6 7 8 9 10 11; do
  ssh hive-builder-$i 'ls -la /blockchain/block_log_5m/'
done
```
