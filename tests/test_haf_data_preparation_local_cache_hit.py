"""Data-preparation step 1 (local cache hit): a tree another job is still extracting into
DATA_CACHE_DIR is not a hit even when its datadir/status already says 0; the job waits for the
extraction through cache-manager get instead. A complete extraction and a finished replay are
immediate hits."""

import io
import os
import subprocess
import tarfile
from pathlib import Path
from typing import Any, Iterator

import pytest
import yaml

from test_replay_running_lock_owner import JOBS

_GitLabLoader: Any = type("_GitLabLoader", (yaml.SafeLoader,), {})
_GitLabLoader.add_constructor("!reference", lambda loader, node: loader.construct_sequence(node))

ROOT = Path(__file__).resolve().parent.parent
CACHE_MANAGER = ROOT / "scripts" / "cache-manager.sh"
TEMPLATE = ROOT / "templates" / "haf_data_preparation.gitlab-ci.yml"
# (cache type, commit variable) each job passes to cache-manager
_CACHE_KEYS = {".prepare_haf_data_5m": ("haf", "HAF_COMMIT"), ".prepare_hived_data_5m": ("hive", "HIVE_COMMIT")}


def _cache_step(job: str) -> str:
    step: str = yaml.load(TEMPLATE.read_text(), Loader=_GitLabLoader)[job]["script"][1]
    fetched = 'CACHE_MANAGER="/tmp/cache-manager.sh"'
    assert fetched in step
    return step.replace(fetched, f'CACHE_MANAGER="{CACHE_MANAGER}"')


def _run_cache_step(tmp_path: Path, job: str, **extra_env: str) -> "subprocess.CompletedProcess[str]":
    _, commit_var = _CACHE_KEYS[job]
    env = {**os.environ, "DATA_CACHE_DIR": str(tmp_path / "dest"), commit_var: "key1", "HAF_CACHE_TYPE": "haf",
           "CACHE_NFS_PATH": str(tmp_path / "nfs"), "CACHE_LOCAL_PATH": str(tmp_path / "local"),
           "SHARED_BLOCK_LOG_LOCAL": str(tmp_path / "absent"), "SHARED_BLOCK_LOG_NFS": str(tmp_path / "absent"),
           **extra_env}
    return subprocess.run(["bash", "-eo", "pipefail", "-c", _cache_step(job)], env=env,
                          capture_output=True, text=True, check=False, timeout=60)


def _write_cache_tars(tmp_path: Path, job: str) -> None:
    """The cache this job's get extracts, in the local tar cache and on NFS."""
    cache_type, _ = _CACHE_KEYS[job]
    (tmp_path / "local").mkdir()
    (tmp_path / "nfs" / cache_type).mkdir(parents=True)
    for tar_path in (tmp_path / "local" / f"{cache_type}_key1.tar", tmp_path / "nfs" / cache_type / "key1.tar"):
        with tarfile.open(tar_path, "w") as tar:
            for name, content in {"./datadir/status": "0\n", "./datadir/state": "payload\n"}.items():
                info = tarfile.TarInfo(name)
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content.encode()))


def _half_extracted_tree(tmp_path: Path) -> Path:
    """What a running extraction has written so far: status already, the rest not yet."""
    dest = tmp_path / "dest"
    (dest / "datadir").mkdir(parents=True)
    (dest / "datadir" / "status").write_text("0\n")
    (dest / ".extraction_started").touch()
    return dest


@pytest.fixture
def extraction_holder(tmp_path: Path) -> Iterator["subprocess.Popen[str]"]:
    """Another job's cache-manager get: holds the destination lock, writes the marker in 2 s, then releases."""
    lock = tmp_path / "dest.lock"
    lock.touch()
    finish = f'sleep 2; echo "state" > "{tmp_path}/dest/datadir/state"; touch "{tmp_path}/dest/.extraction_complete"'
    holder = subprocess.Popen(["flock", "-x", str(lock), "-c", f"echo held; {finish}"],
                              stdout=subprocess.PIPE, text=True)
    assert holder.stdout is not None
    assert holder.stdout.readline() == "held\n"
    yield holder
    holder.kill()
    holder.wait()


@pytest.mark.parametrize("job", JOBS)
def test_job_starting_during_extraction_waits_and_reuses_it(
        tmp_path: Path, job: str, extraction_holder: "subprocess.Popen[str]") -> None:
    _write_cache_tars(tmp_path, job)
    dest = _half_extracted_tree(tmp_path)

    result = _run_cache_step(tmp_path, job)

    assert result.returncode == 0, result.stdout + result.stderr
    assert extraction_holder.poll() == 0
    assert "Local cache hit for" not in result.stdout
    assert "Cache already extracted by another job" in result.stderr
    assert (dest / "datadir" / "state").read_text() == "state\n"


@pytest.mark.parametrize("job", JOBS)
def test_job_timing_out_on_extraction_does_not_replay_over_it(
        tmp_path: Path, job: str, extraction_holder: "subprocess.Popen[str]") -> None:
    _write_cache_tars(tmp_path, job)
    dest = _half_extracted_tree(tmp_path)

    result = _run_cache_step(tmp_path, job, CACHE_EXTRACT_LOCK_TIMEOUT="1")

    assert result.returncode == 1, result.stdout + result.stderr
    assert "Local cache hit for" not in result.stdout
    assert "not replaying over it" in result.stdout
    assert extraction_holder.poll() is None
    assert not (dest / ".extraction_complete").exists()


@pytest.mark.parametrize("job", JOBS)
@pytest.mark.parametrize("tree", ["extraction", "replay"])
def test_complete_tree_is_an_immediate_local_hit(tmp_path: Path, job: str, tree: str) -> None:
    _write_cache_tars(tmp_path, job)
    dest = tmp_path / "dest"
    (dest / "datadir").mkdir(parents=True)
    (dest / "datadir" / "status").write_text("0\n")
    (dest / "datadir" / "state").write_text("local\n")
    if tree == "extraction":
        (dest / ".extraction_complete").write_text("job_id=1\n")
    else:
        # A replay's job has released replay_running, but the lock file of an earlier get remains
        (tmp_path / "dest.lock").touch()

    result = _run_cache_step(tmp_path, job)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Local cache hit for" in result.stdout
    assert "Extracting" not in result.stderr
    assert (dest / "datadir" / "state").read_text() == "local\n"


def test_interrupted_extraction_is_not_a_local_hit_and_is_replaced(tmp_path: Path) -> None:
    job = JOBS[0]
    _write_cache_tars(tmp_path, job)
    dest = _half_extracted_tree(tmp_path)

    result = _run_cache_step(tmp_path, job)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Local cache hit for" not in result.stdout
    assert "Interrupted extraction" in result.stderr
    assert (dest / "datadir" / "state").read_text() == "payload\n"
    assert (dest / ".extraction_complete").is_file()
    assert not (dest / ".extraction_started").exists()


@pytest.mark.parametrize("status", ["1", None])
def test_check_local_rejects_a_tree_without_status_0(tmp_path: Path, status: "str | None") -> None:
    dest = tmp_path / "dest"
    (dest / "datadir").mkdir(parents=True)
    (dest / ".extraction_complete").touch()
    if status is not None:
        (dest / "datadir" / "status").write_text(f"{status}\n")

    result = subprocess.run(["bash", str(CACHE_MANAGER), "check-local", str(dest)],
                            capture_output=True, text=True, check=False)

    assert result.returncode == 1, result.stderr
