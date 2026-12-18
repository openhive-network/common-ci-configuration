"""Concurrent data preparation on a fresh cache: of three jobs running the template's prepare
step against one DATA_CACHE_DIR, one replays and the other two wait for it and reuse its datadir.
No job may lock or create a path the replaying job deletes and re-creates (datadir, shm_dir)."""

import os
import re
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
CACHE_MANAGER = ROOT / "scripts" / "cache-manager.sh"
TEMPLATE = ROOT / "templates" / "haf_data_preparation.gitlab-ci.yml"
JOB_IDS = ("3001", "3002", "3003")


def _job(job: str) -> dict[str, Any]:
    templates: dict[str, dict[str, Any]] = yaml.load(TEMPLATE.read_text(), Loader=_GitLabLoader)
    return templates[job]


def _stub(path: Path, body: str) -> Path:
    path.write_text(f"#!/bin/bash\n{body}\n")
    path.chmod(0o755)
    return path


def _stubs(tmp_path: Path) -> Path:
    """curl, docker and run_hived_img.sh standing in for the network and the replay container."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    replays = tmp_path / "replays"
    prepare = _stub(tmp_path / "prepare.sh",
                    'for a; do if [[ "$a" == --data-base-dir=* ]]; then mkdir -p "${a#*=}/datadir" "${a#*=}/shm_dir"; fi; done')
    run_hived = _stub(tmp_path / "run_hived_img.sh",
                      f'echo "$CI_JOB_ID" >> "{replays}"\n'
                      'for a; do if [[ "$a" == --data-dir=* ]]; then echo "$CI_JOB_ID" > "${a#*=}/replayed_by"; fi; done')
    common = _stub(tmp_path / "common.sh", "")
    # Slow and atomic: widens the window between the replaying job's rm and its mkdir of datadir,
    # and a job never executes a fetched script while another job rewrites it
    _stub(bin_dir / "curl",
          'sleep 1; url=""; out=""\n'
          'while [[ $# -gt 0 ]]; do case "$1" in -o) out="$2"; shift;; -*) ;; *) url="$1";; esac; shift; done\n'
          f'case "$url" in */prepare_data_and_shm_dir.sh) src="{prepare}";; */run_hived_img.sh) src="{run_hived}";;'
          f' *) src="{common}";; esac\n'
          'cp "$src" "$out.$$" && mv -f "$out.$$" "$out"')
    _stub(bin_dir / "docker", '[[ "$1" == wait ]] && { sleep 3; echo 0; }; exit 0')
    return bin_dir


def _start(tmp_path: Path, job: str, job_id: str, bin_dir: Path) -> "subprocess.Popen[str]":
    """The job's prepare step, then its after_script lock release, as one GitLab job runs them."""
    definition = _job(job)
    prepare_step: str = definition["script"][1]
    fetched = 'CACHE_MANAGER="/tmp/cache-manager.sh"'
    assert fetched in prepare_step
    prepare_step = prepare_step.replace(fetched, f'CACHE_MANAGER="{CACHE_MANAGER}"')
    project_dir = tmp_path / f"job{job_id}"
    project_dir.mkdir()
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "CI_JOB_ID": job_id,
           "CI_PROJECT_DIR": str(project_dir), "SUBMODULE_DIR": str(project_dir), "SCRIPTS_PATH": str(tmp_path),
           "DATA_CACHE_DIR": str(tmp_path / "cache"), "HAF_COMMIT": "key1", "HIVE_COMMIT": "key1",
           "HAF_CACHE_TYPE": "haf", "HAF_IMAGE_NAME": "img:tag", "HIVED_IMAGE_NAME": "img:tag",
           "HIVE_SCRIPTS_REF": "develop", "BLOCK_LOG_SOURCE_DIR": "", "CONFIG_INI_SOURCE": "",
           "BUILD_DATA_SCRIPT": str(BUILD_DATA), "CACHE_NFS_PATH": str(tmp_path / "nfs"),
           "CACHE_LOCAL_PATH": str(tmp_path / "local"), "SHARED_BLOCK_LOG_LOCAL": str(tmp_path / "absent"),
           "SHARED_BLOCK_LOG_NFS": str(tmp_path / "absent"), "LOCK_WAIT_INTERVAL": "1",
           "LOG_FILE": str(project_dir / "build_data.log"),
           "PREPARE_STEP": prepare_step, "RELEASE_STEP": definition["after_script"][0]}
    return subprocess.Popen(
        ["bash", "-c", 'status=0; bash -eo pipefail -c "$PREPARE_STEP" || status=$?; bash -c "$RELEASE_STEP"; exit $status'],
        env=env, cwd=project_dir, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )


@pytest.mark.parametrize("job", JOBS)
def test_three_concurrent_jobs_on_a_fresh_cache_replay_once(tmp_path: Path, job: str) -> None:
    bin_dir = _stubs(tmp_path)

    runs = {}
    for job_id in JOB_IDS:
        runs[job_id] = _start(tmp_path, job, job_id, bin_dir)
        time.sleep(0.3)
    outputs = {job_id: run.communicate(timeout=120)[0] for job_id, run in runs.items()}

    for job_id, run in runs.items():
        assert run.returncode == 0, outputs[job_id]
        assert "Already exists" not in outputs[job_id]
        assert "File exists" not in outputs[job_id]
    replayers = (tmp_path / "replays").read_text().split()
    assert len(replayers) == 1, replayers
    reusers = [job_id for job_id in JOB_IDS if job_id not in replayers]
    for job_id in reusers:
        assert "Previous replay datadir is valid" in outputs[job_id], outputs[job_id]
    datadir = tmp_path / "cache" / "datadir"
    assert datadir.is_dir()
    assert (datadir / "status").read_text() == "0\n"
    assert (datadir / "replayed_by").read_text() == f"{replayers[0]}\n"
    assert not (tmp_path / "cache" / "replay_running").exists()


@pytest.mark.parametrize("job", JOBS)
def test_no_flock_on_a_path_a_replay_deletes(job: str) -> None:
    scripts = "\n".join(_job(job)["script"])
    flocked = re.findall(r"\bflock\b[^\n]*", scripts)

    assert not [line for line in flocked if re.search(r"datadir|shm_dir", line)], flocked
