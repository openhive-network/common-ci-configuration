"""A DATA_CACHE tree another job still uses survives: the prepare jobs' after_script skips it while
its lock is held or a job is registered in consumers/, and a finished replay is marked complete by
its own job, so the first get afterwards reuses it instead of extracting over it."""

import os
import subprocess
import time
from pathlib import Path
from typing import Any, Self

import pytest
import yaml

from test_replay_running_lock_owner import JOBS

_GitLabLoader: Any = type("_GitLabLoader", (yaml.SafeLoader,), {})
_GitLabLoader.add_constructor("!reference", lambda loader, node: loader.construct_sequence(node))

ROOT = Path(__file__).resolve().parent.parent
CACHE_MANAGER = ROOT / "scripts" / "cache-manager.sh"
COPY_DATADIR = ROOT / "haf-app-tools" / "scripts" / "copy_datadir.sh"
TEMPLATE = ROOT / "templates" / "haf_data_preparation.gitlab-ci.yml"
_CACHE_TYPES = {".prepare_haf_data_5m": "haf", ".prepare_hived_data_5m": "hive"}
_FOUR_HOURS = 4 * 3600
_PGDATA_DIRS = ("pg_notify", "pg_serial", "pg_snapshots", "pg_replslot", "pg_dynshmem", "pg_commit_ts", "pg_stat",
                "pg_logical", "pg_subtrans", "pg_multixact", "pg_twophase", "pg_tblspc", "pg_wal")


def _stub(path: Path, body: str) -> Path:
    path.write_text(f"#!/bin/bash\n{body}\n")
    path.chmod(0o755)
    return path


class _Cache:
    """One builder's caches and a DATA_CACHE tree; sudo and chown are stubs run as this user."""

    def __init__(self: Self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.tree = tmp_path / "tree"
        self.consumers = self.tree / "consumers"
        self.marker = self.tree / ".extraction_complete"
        self.replay_lock = self.tree / "replay_running"
        self.pgdata = self.tree / "datadir" / "haf_db_store" / "pgdata"
        self.tablespace_link = self.pgdata / "pg_tblspc" / "16396"
        self.job_response = tmp_path / "job.json"
        self.chown_fails = tmp_path / "chown_fails"
        self.bin_dir = tmp_path / "bin"
        self.bin_dir.mkdir()
        # Drops sudo's options (and -u's user)
        _stub(self.bin_dir / "sudo",
              'while [[ "$1" == -* ]]; do [[ "$1" == *u* ]] && shift; shift; done; exec "$@"')
        _stub(self.bin_dir / "chown", f'[[ ! -e "{self.chown_fails}" ]]')
        _stub(self.bin_dir / "curl", f'[[ -e "{self.job_response}" ]] || exit 22; echo "$(< "{self.job_response}")"')
        (tmp_path / "local").mkdir()
        (tmp_path / "nfs").mkdir()

    def env(self: Self, job_id: str) -> "dict[str, str]":
        absent = str(self.tmp_path / "absent")
        return {**os.environ, "PATH": f"{self.bin_dir}{os.pathsep}{os.environ['PATH']}", "CI_JOB_ID": job_id,
                "CI_PROJECT_ID": "1", "CI_API_V4_URL": "http://gitlab.invalid/api/v4", "CI_JOB_TOKEN": "token",
                "CACHE_NFS_PATH": str(self.tmp_path / "nfs"), "CACHE_LOCAL_PATH": str(self.tmp_path / "local"),
                "SHARED_BLOCK_LOG_LOCAL": absent, "SHARED_BLOCK_LOG_NFS": absent, "BLOCK_LOG_SOURCE_DIR": absent}

    def run(self: Self, job_id: str, *args: str) -> "subprocess.CompletedProcess[str]":
        return subprocess.run(["bash", str(CACHE_MANAGER), *args], env=self.env(job_id),
                              capture_output=True, text=True, check=False, timeout=60)

    def after_script(self: Self, job: str, job_id: str) -> "subprocess.CompletedProcess[str]":
        script = "\n".join(yaml.load(TEMPLATE.read_text(), Loader=_GitLabLoader)[job]["after_script"])
        fetched = 'CACHE_MANAGER="/tmp/cache-manager.sh"'
        assert fetched in script
        wrapper = _stub(self.tmp_path / "cache-manager.sh", f'exec bash "{CACHE_MANAGER}" "$@"')
        env = {**self.env(job_id), "DATA_CACHE_DIR": str(self.tree), "HAF_CACHE_TYPE": "haf",
               "HAF_COMMIT": "key1", "HIVE_COMMIT": "key1"}
        return subprocess.run(["bash", "-c", script.replace(fetched, f'CACHE_MANAGER="{wrapper}"')], env=env,
                              capture_output=True, text=True, check=False, timeout=60)

    def finished_replay(self: Self, owner: str) -> None:
        """What build_data.sh leaves behind, its job still holding replay_running."""
        for name in _PGDATA_DIRS:
            (self.pgdata / name).mkdir(parents=True)
        (self.pgdata / "PG_VERSION").write_text("17\n")
        (self.pgdata / "postgresql.auto.conf").touch()
        (self.pgdata.parent / "tablespace").mkdir()
        self.tablespace_link.symlink_to("/home/hived/datadir/haf_db_store/tablespace")
        (self.tree / "datadir" / "status").write_text("0\n")
        (self.tree / "datadir" / "origin").write_text("replay\n")
        self.replay_lock.write_text(f"{owner}\n")

    def store_and_finish(self: Self, job_id: str) -> "subprocess.CompletedProcess[str]":
        put = self.run(job_id, "put", "haf", "key1", str(self.tree))
        assert put.returncode == 0, put.stderr
        return self.run(job_id, "finish-replay", "haf", str(self.tree))

    def extracted(self: Self, cache_type: str) -> None:
        """A complete extraction whose local tar exists."""
        (self.tree / "datadir").mkdir(parents=True)
        (self.tree / "datadir" / "status").write_text("0\n")
        self.marker.touch()
        (self.tmp_path / "local" / f"{cache_type}_key1.tar").touch()

    def register(self: Self, job_id: str, age: int = 0) -> None:
        self.consumers.mkdir(exist_ok=True)
        marker = self.consumers / job_id
        marker.touch()
        os.utime(marker, (time.time() - age,) * 2)


@pytest.fixture
def cache(tmp_path: Path) -> _Cache:
    return _Cache(tmp_path)


def test_get_reuses_the_replay_its_job_finished(cache: _Cache) -> None:
    cache.finished_replay(owner="1111")

    finish = cache.store_and_finish("1111")

    assert finish.returncode == 0, finish.stderr
    assert cache.marker.is_file()
    assert os.readlink(cache.tablespace_link) == "../../tablespace"
    assert cache.pgdata.stat().st_mode & 0o777 == 0o700
    cache.replay_lock.unlink()
    reused = cache.tree / "datadir" / "origin"
    inode = reused.stat().st_ino
    get = cache.run("2222", "get", "haf", "key1", str(cache.tree))
    assert get.returncode == 0, get.stderr
    assert "Cache already extracted by another job" in get.stderr
    assert "Incomplete extraction detected" not in get.stderr
    assert reused.stat().st_ino == inode
    assert (cache.consumers / "2222").exists()


def test_failed_fix_leaves_the_replay_to_be_extracted_over(cache: _Cache) -> None:
    cache.finished_replay(owner="1111")
    cache.chown_fails.touch()

    assert cache.store_and_finish("1111").returncode == 1
    assert not cache.marker.exists()

    cache.chown_fails.unlink()
    cache.replay_lock.unlink()
    get = cache.run("2222", "get", "haf", "key1", str(cache.tree))
    assert get.returncode == 0, get.stderr
    assert "Incomplete extraction detected" in get.stderr
    assert cache.marker.is_file()


@pytest.mark.parametrize("released", [False, True])
def test_finish_replay_leaves_a_tree_its_job_did_not_replay(cache: _Cache, released: bool) -> None:
    cache.finished_replay(owner="1111")
    if released:
        cache.replay_lock.unlink()

    finish = cache.run("2222", "finish-replay", "haf", str(cache.tree))

    assert finish.returncode == 0, finish.stderr
    assert not cache.marker.exists()
    assert os.readlink(cache.tablespace_link) == "/home/hived/datadir/haf_db_store/tablespace"


def test_put_of_a_reused_tree_keeps_its_pgdata_mode(cache: _Cache) -> None:
    cache.finished_replay(owner="1111")
    assert cache.store_and_finish("1111").returncode == 0
    cache.replay_lock.unlink()

    assert cache.run("2222", "put", "haf", "key1", str(cache.tree)).returncode == 0

    assert cache.pgdata.stat().st_mode & 0o777 == 0o700


def test_check_local_is_no_hit_until_the_replaying_job_has_released_the_tree(cache: _Cache) -> None:
    cache.finished_replay(owner="1111")

    assert cache.run("2222", "check-local", str(cache.tree)).returncode == 1
    assert not cache.consumers.exists()

    cache.replay_lock.unlink()
    assert cache.run("2222", "check-local", str(cache.tree)).returncode == 0
    assert (cache.consumers / "2222").exists()


@pytest.mark.parametrize("job", JOBS)
def test_after_script_cleans_up_an_unused_tree(cache: _Cache, job: str) -> None:
    cache.extracted(_CACHE_TYPES[job])
    cache.register("1111")
    lock = cache.tmp_path / "tree.lock"
    lock.touch()
    inode = lock.stat().st_ino

    result = cache.after_script(job, "1111")

    assert "No consumers remaining, cleaning up" in result.stderr
    assert not cache.tree.exists()
    assert lock.stat().st_ino == inode


@pytest.mark.parametrize("job", JOBS)
def test_after_script_keeps_a_tree_whose_get_has_returned(cache: _Cache, job: str) -> None:
    cache_type = _CACHE_TYPES[job]
    cache.extracted(cache_type)
    (cache.tmp_path / "nfs" / cache_type).mkdir()
    (cache.tmp_path / "nfs" / cache_type / "key1.tar").touch()
    assert cache.run("2222", "get", cache_type, "key1", str(cache.tree)).returncode == 0

    result = cache.after_script(job, "1111")

    assert "still registered: 2222" in result.stderr
    assert cache.marker.exists()


@pytest.mark.parametrize("job", JOBS)
def test_after_script_keeps_a_tree_whose_lock_is_held(cache: _Cache, job: str) -> None:
    cache.extracted(_CACHE_TYPES[job])
    lock = cache.tmp_path / "tree.lock"
    lock.touch()
    with subprocess.Popen(["flock", "-x", str(lock), "-c", "echo held; read -r _"],
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as holder:
        assert holder.stdout is not None
        assert holder.stdout.readline() == "held\n"
        result = cache.after_script(job, "1111")
        holder.communicate("\n")

    assert "another job holds its lock" in result.stderr
    assert cache.marker.exists()


@pytest.mark.parametrize("job", JOBS)
def test_after_script_keeps_a_tree_another_job_is_replaying(cache: _Cache, job: str) -> None:
    cache.extracted(_CACHE_TYPES[job])
    cache.replay_lock.write_text("2222\n")

    result = cache.after_script(job, "1111")

    assert "job 2222 is replaying there" in result.stderr
    assert cache.marker.exists()


@pytest.mark.parametrize(("age", "response", "kept"), [
    (0, None, True),
    (0, '{"id":2222,"status":"running","pipeline":{"id":9,"status":"failed"}}', True),
    (0, '{"id":2222,"status":"success","pipeline":{"id":9,"status":"running"}}', False),
    (_FOUR_HOURS - 60, None, True),
    (_FOUR_HOURS + 60, None, False),
])
def test_consumer_marker_counts_until_its_job_ended_or_it_is_4_hours_old(
        cache: _Cache, age: int, response: "str | None", kept: bool) -> None:
    cache.extracted("haf")
    cache.register("2222", age)
    if response is not None:
        cache.job_response.write_text(response)

    result = cache.run("1111", "cleanup-tree", "haf", "key1", str(cache.tree))

    assert result.returncode == 0, result.stderr
    assert cache.tree.exists() == kept


def test_cleanup_tree_keeps_a_tree_without_a_local_tar(cache: _Cache) -> None:
    cache.extracted("haf")
    (cache.tmp_path / "local" / "haf_key1.tar").unlink()

    assert cache.run("1111", "cleanup-tree", "haf", "key1", str(cache.tree)).returncode == 0

    assert cache.marker.exists()


def test_copy_datadir_registers_as_a_reader_of_the_tree_it_copies(cache: _Cache) -> None:
    cache.extracted("haf")
    scripts = cache.tmp_path / "scripts"
    scripts.mkdir()
    (scripts / "copy_datadir.sh").write_text(COPY_DATADIR.read_text())
    _stub(scripts / "cache-manager.sh", f'exec bash "{CACHE_MANAGER}" "$@"')
    datadir = cache.tmp_path / "datadir"
    env = {**cache.env("2222"), "DATA_SOURCE": str(cache.tree), "DATADIR": str(datadir),
           "SHM_DIR": str(cache.tmp_path / "shm_dir")}

    result = subprocess.run(["bash", str(scripts / "copy_datadir.sh")], env=env, check=False,
                            capture_output=True, text=True, timeout=60)

    assert result.returncode == 0, result.stderr
    assert (datadir / "status").read_text() == "0\n"
    assert (cache.consumers / "2222").exists()
