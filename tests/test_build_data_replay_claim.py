"""replay_running claim: of two build_data.sh runs waiting on one DATA_CACHE, exactly one
claims the lock and replays; the other waits for it and reuses the result without touching
the datadir it built."""

import os
import subprocess
import time
from pathlib import Path

from typing import Any

import pytest
import yaml

from test_replay_running_lock_owner import JOBS

_GitLabLoader: Any = type("_GitLabLoader", (yaml.SafeLoader,), {})
_GitLabLoader.add_constructor("!reference", lambda loader, node: loader.construct_sequence(node))

ROOT = Path(__file__).resolve().parent.parent
BUILD_DATA = ROOT / "scripts" / "build_data.sh"
TEMPLATE = ROOT / "templates" / "haf_data_preparation.gitlab-ci.yml"


def _stub(path: Path, body: str) -> Path:
    path.write_text(f"#!/bin/bash\n{body}\n")
    path.chmod(0o755)
    return path


def _start(tmp_path: Path, data_cache: Path, job_id: str) -> "subprocess.Popen[str]":
    bin_dir = tmp_path / "bin"
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "CI_JOB_ID": job_id,
           "LOCK_WAIT_INTERVAL": "1", "LOG_FILE": str(tmp_path / f"{job_id}.log")}
    return subprocess.Popen(
        ["bash", str(BUILD_DATA), "img:tag", f"--data-cache={data_cache}",
         f"--run-script={tmp_path / 'run_hived_img.sh'}"],
        env=env, cwd=tmp_path, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )


def _release(data_cache: Path, job_id: str) -> None:
    step = yaml.load(TEMPLATE.read_text(), Loader=_GitLabLoader)[JOBS[0]]["after_script"][0]
    env = {**os.environ, "DATA_CACHE_DIR": str(data_cache), "CI_JOB_ID": job_id}
    subprocess.run(["bash", "-c", step], env=env, capture_output=True, text=True, check=True)


@pytest.mark.parametrize("previous_lock", ["released", "stale"])
def test_one_of_two_waiters_replays_and_the_other_reuses_it(tmp_path: Path, previous_lock: str) -> None:
    replays = tmp_path / "replays"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    prepare = _stub(tmp_path / "prepare.sh",
                    'for a; do if [[ "$a" == --data-base-dir=* ]]; then mkdir -p "${a#*=}/datadir" "${a#*=}/shm_dir"; fi; done')
    _stub(bin_dir / "curl", f'while [[ $# -gt 0 ]]; do [[ "$1" == -o ]] && cp "{prepare}" "$2"; shift; done')
    _stub(bin_dir / "docker", '[[ "$1" == wait ]] && { sleep 3; echo 0; }; exit 0')
    _stub(tmp_path / "run_hived_img.sh",
          f'echo "$CI_JOB_ID" >> "{replays}"\n'
          'for a; do if [[ "$a" == --data-dir=* ]]; then echo "$CI_JOB_ID" > "${a#*=}/replayed_by"; fi; done')
    data_cache = tmp_path / "cache"
    (data_cache / "datadir").mkdir(parents=True)
    (data_cache / "datadir" / "status").write_text("1\n")
    lock = data_cache / "replay_running"
    lock.write_text("1111\n")
    if previous_lock == "stale":
        os.utime(lock, (0, 0))

    runs = {job_id: _start(tmp_path, data_cache, job_id) for job_id in ("2001", "2002")}
    if previous_lock == "released":
        time.sleep(1.5)
        lock.unlink()

    deadline = time.monotonic() + 60
    while all(run.poll() is None for run in runs.values()):
        assert time.monotonic() < deadline, "neither run finished"
        time.sleep(0.2)
    winner = next(job_id for job_id, run in runs.items() if run.poll() is not None)
    loser = next(job_id for job_id in runs if job_id != winner)
    winner_out = runs[winner].communicate()[0]

    assert runs[winner].returncode == 0, winner_out
    assert replays.read_text() == f"{winner}\n"
    assert lock.read_text() == f"{winner}\n"
    assert runs[loser].poll() is None, "the loser must still wait for the winner's lock"

    _release(data_cache, winner)
    loser_out = runs[loser].communicate(timeout=30)[0]

    assert runs[loser].returncode == 0, loser_out
    assert "Previous replay datadir is valid" in loser_out
    assert "performing fresh replay" not in loser_out
    assert replays.read_text() == f"{winner}\n"
    assert (data_cache / "datadir" / "replayed_by").read_text() == f"{winner}\n"
    assert not lock.exists()


def test_build_data_never_removes_a_datadir_whose_lock_it_does_not_hold(tmp_path: Path) -> None:
    data_cache = tmp_path / "cache"
    (data_cache / "datadir").mkdir(parents=True)
    (data_cache / "datadir" / "status").write_text("1\n")
    lock = data_cache / "replay_running"
    lock.write_text("1111\n")
    # A run without the claim guard's flock cannot claim and must keep waiting, never replay
    guard = tmp_path / "cache.replay_claim"
    guard.touch()
    env = {**os.environ, "CI_JOB_ID": "2001", "LOCK_WAIT_INTERVAL": "1", "MAX_LOCK_WAIT": "2"}
    holder = subprocess.Popen(["flock", "-x", str(guard), "sleep", "5"])
    try:
        time.sleep(0.5)
        result = subprocess.run(
            ["timeout", "4", "bash", str(BUILD_DATA), "img:tag", f"--data-cache={data_cache}",
             "--run-script=/bin/true"],
            env=env, cwd=tmp_path, capture_output=True, text=True, check=False,
        )
    finally:
        holder.wait()

    assert result.returncode == 124, result.stdout + result.stderr
    assert "performing fresh replay" not in result.stdout
    assert lock.read_text() == "1111\n"
    assert (data_cache / "datadir" / "status").exists()
