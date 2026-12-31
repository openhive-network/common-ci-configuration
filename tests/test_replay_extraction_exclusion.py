"""A build_data.sh replay and a cache-manager get in one DATA_CACHE: whichever starts first, the
other waits for it and leaves its tree alone, until the replaying job has released
replay_running. A wait that times out fails and touches nothing."""

import io
import os
import subprocess
import tarfile
import time
from pathlib import Path
from typing import Callable, Iterator, Self

import pytest

ROOT = Path(__file__).resolve().parent.parent
BUILD_DATA = ROOT / "scripts" / "build_data.sh"
CACHE_MANAGER = ROOT / "scripts" / "cache-manager.sh"


def _stub(path: Path, body: str) -> Path:
    path.write_text(f"#!/bin/bash\n{body}\n")
    path.chmod(0o755)
    return path


def _wait_for(condition: Callable[[], bool], what: str) -> None:
    deadline = time.monotonic() + 30
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        time.sleep(0.05)


class _Builder:
    """One builder's cache directory, with a replay and a tar the test holds until released."""

    def __init__(self: Self, tmp_path: Path) -> None:
        self.tmp_path = tmp_path
        self.data_cache = tmp_path / "cache"
        self.lock = self.data_cache / "replay_running"
        self.replays = tmp_path / "replays"
        self.finish_replay = tmp_path / "finish_replay"
        self.extracting = tmp_path / "extracting"
        self.finish_extraction = tmp_path / "finish_extraction"
        self.runs: "list[subprocess.Popen[str]]" = []
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        prepare = _stub(
            tmp_path / "prepare.sh",
            'for a; do if [[ "$a" == --data-base-dir=* ]]; then mkdir -p "${a#*=}/datadir" "${a#*=}/shm_dir"; fi; done')
        _stub(bin_dir / "curl", f'while [[ $# -gt 0 ]]; do [[ "$1" == -o ]] && cp "{prepare}" "$2"; shift; done')
        # `docker logs -f` outlives build_data.sh here, as it may in a job
        _stub(bin_dir / "docker",
              f'case "$1" in wait) until [[ -e "{self.finish_replay}" ]]; do sleep 0.1; done; echo 0;;\n'
              'logs) exec sleep 20 >/dev/null 2>&1;; esac')
        # The real extraction comes last: until then the tree has no datadir/status
        _stub(bin_dir / "tar",
              f'touch "{self.extracting}"; until [[ -e "{self.finish_extraction}" ]]; do sleep 0.1; done\n'
              'PATH="${PATH#*:}" exec tar "$@"')
        _stub(tmp_path / "run_hived_img.sh",
              'for a; do if [[ "$a" == --data-dir=* ]]; then echo replay > "${a#*=}/origin"; fi; done\n'
              f'echo "$CI_JOB_ID" >> "{self.replays}"')
        self.env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                    "LOCK_WAIT_INTERVAL": "1", "CACHE_NFS_PATH": str(tmp_path / "nfs"),
                    "CACHE_LOCAL_PATH": str(tmp_path / "local"), "SHARED_BLOCK_LOG_LOCAL": str(tmp_path / "absent"),
                    "SHARED_BLOCK_LOG_NFS": str(tmp_path / "absent")}
        (tmp_path / "local").mkdir()
        with tarfile.open(tmp_path / "local" / "myapp_key1.tar", "w") as tar:
            for name, content in {"./datadir/status": "0\n", "./datadir/origin": "tar\n"}.items():
                info = tarfile.TarInfo(name)
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content.encode()))

    def _start(self: Self, job_id: str, command: "list[str]", **extra_env: str) -> "subprocess.Popen[str]":
        env = {**self.env, "CI_JOB_ID": job_id, "LOG_FILE": str(self.tmp_path / f"{job_id}.log"), **extra_env}
        with self.output(job_id).open("w") as output:
            run = subprocess.Popen(["bash", *command], env=env, cwd=self.tmp_path,
                                   stdout=output, stderr=subprocess.STDOUT, text=True)
        self.runs.append(run)
        return run

    def output(self: Self, job_id: str) -> Path:
        return self.tmp_path / f"{job_id}.out"

    def build_data(self: Self, job_id: str, **extra_env: str) -> "subprocess.Popen[str]":
        return self._start(job_id, [str(BUILD_DATA), "img:tag", f"--data-cache={self.data_cache}",
                                    f"--run-script={self.tmp_path / 'run_hived_img.sh'}"], **extra_env)

    def get(self: Self, job_id: str, **extra_env: str) -> "subprocess.Popen[str]":
        return self._start(job_id, [str(CACHE_MANAGER), "get", "myapp", "key1", str(self.data_cache)], **extra_env)

    def origin(self: Self) -> str:
        return (self.data_cache / "datadir" / "origin").read_text()

    def tree(self: Self, status: str, replay_owner: str = "") -> None:
        """A tree an earlier replay left."""
        (self.data_cache / "datadir").mkdir(parents=True)
        (self.data_cache / "datadir" / "status").write_text(f"{status}\n")
        (self.data_cache / "datadir" / "origin").write_text("earlier\n")
        if replay_owner:
            self.lock.write_text(f"{replay_owner}\n")


@pytest.fixture
def builder(tmp_path: Path) -> Iterator[_Builder]:
    result = _Builder(tmp_path)
    yield result
    for run in result.runs:
        run.kill()
        run.wait()


def test_waiter_for_a_replay_reuses_an_extraction_that_started_meanwhile(builder: _Builder) -> None:
    builder.tree(status="0", replay_owner="1111")
    waiter = builder.build_data("2001", LOCK_WAIT_INTERVAL="3")
    _wait_for(lambda: "Waiting... (waited 0s" in builder.output("2001").read_text(), "the waiter to poll")

    builder.lock.unlink()
    get = builder.get("2002")
    _wait_for(builder.extracting.exists, "the extraction")
    assert not (builder.data_cache / "datadir").exists()
    time.sleep(4)
    assert waiter.poll() is None, builder.output("2001").read_text()
    builder.finish_extraction.touch()

    assert get.wait(30) == 0, builder.output("2002").read_text()
    assert waiter.wait(30) == 0, builder.output("2001").read_text()
    output = builder.output("2001").read_text()
    assert "Waiting up to 3600s for" in output
    assert "Previous replay datadir is valid" in output
    assert "performing fresh replay" not in output
    assert not builder.replays.exists()
    assert builder.origin() == "tar\n"
    assert (builder.data_cache / ".extraction_complete").exists()
    assert (builder.data_cache / "consumers" / "2001").exists()
    assert not builder.lock.exists()


def test_get_waits_until_the_replaying_job_releases_the_tree(builder: _Builder) -> None:
    builder.finish_extraction.touch()
    replay = builder.build_data("2001")
    _wait_for(builder.replays.exists, "the replay")
    get = builder.get("2002")
    time.sleep(2)
    assert get.poll() is None, builder.output("2002").read_text()
    assert builder.origin() == "replay\n"

    # The replay has ended, but its job still has to store the tree
    builder.finish_replay.touch()
    assert replay.wait(30) == 0, builder.output("2001").read_text()
    _wait_for(lambda: "Job 2001 is replaying" in builder.output("2002").read_text(), "get to see replay_running")
    assert (builder.data_cache / "consumers" / "2002").exists()
    assert get.poll() is None
    assert builder.origin() == "replay\n"
    assert builder.lock.read_text() == "2001\n"

    builder.lock.unlink()
    assert get.wait(30) == 0, builder.output("2002").read_text()
    assert builder.origin() == "tar\n"


@pytest.mark.parametrize("replay_ended", [False, True])
def test_get_timing_out_on_a_replay_reports_in_progress(builder: _Builder, replay_ended: bool) -> None:
    builder.finish_extraction.touch()
    replay = builder.build_data("2001")
    _wait_for(builder.replays.exists, "the replay")
    if replay_ended:
        builder.finish_replay.touch()
        assert replay.wait(30) == 0

    get = builder.get("2002", CACHE_EXTRACT_LOCK_TIMEOUT="1")

    assert get.wait(30) == 2, builder.output("2002").read_text()
    assert "still in progress (not a cache miss)" in builder.output("2002").read_text()
    assert builder.origin() == "replay\n"
    assert builder.lock.read_text() == "2001\n"


def test_get_replaces_the_tree_of_a_dead_replay(builder: _Builder) -> None:
    builder.finish_extraction.touch()
    builder.tree(status="1", replay_owner="1111")
    os.utime(builder.lock, (0, 0))

    assert builder.get("2002").wait(30) == 0, builder.output("2002").read_text()

    assert builder.origin() == "tar\n"
    assert not builder.lock.exists()


def test_waiter_timing_out_on_a_replay_fails_and_keeps_its_tree(builder: _Builder) -> None:
    builder.tree(status="1", replay_owner="1111")

    waiter = builder.build_data("2001", MAX_LOCK_WAIT="1")

    assert waiter.wait(30) == 1
    assert "ERROR: Timeout after" in builder.output("2001").read_text()
    assert builder.origin() == "earlier\n"
    assert builder.lock.read_text() == "1111\n"


def test_replay_replaces_an_interrupted_extraction_and_its_markers(builder: _Builder) -> None:
    builder.tree(status="0")
    (builder.data_cache / ".extraction_started").touch()
    builder.finish_replay.touch()

    assert builder.build_data("2001").wait(30) == 0, builder.output("2001").read_text()

    assert builder.origin() == "replay\n"
    assert not (builder.data_cache / ".extraction_started").exists()


def test_replay_over_a_failed_tree_drops_the_completion_marker(builder: _Builder) -> None:
    builder.tree(status="1")
    (builder.data_cache / ".extraction_complete").touch()
    builder.build_data("2001")
    _wait_for(builder.replays.exists, "the replay")

    assert not (builder.data_cache / ".extraction_complete").exists()


def test_get_never_replaces_a_lock_file_another_job_holds(builder: _Builder) -> None:
    builder.finish_extraction.touch()
    lock = builder.tmp_path / "cache.lock"
    lock.touch()
    with subprocess.Popen(["flock", "-x", str(lock), "sleep", "3"]):
        time.sleep(0.5)
        inode = lock.stat().st_ino
        assert builder.get("2002", CACHE_STALE_LOCK_MINUTES="0").wait(30) == 0

    assert lock.stat().st_ino == inode
