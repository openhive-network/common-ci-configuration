""".haf_app_fetch_haf_cache hands out the shared HAF tree only after cache-manager checked it under
its lock and registered the job in consumers/: a complete tree is an immediate hit, a tree another
job is still writing is waited for, and a wait that times out fails the job."""

import os
import subprocess
import tarfile
from pathlib import Path
from typing import Any, Iterator

import pytest
import yaml

_GitLabLoader: Any = type("_GitLabLoader", (yaml.SafeLoader,), {})
_GitLabLoader.add_constructor("!reference", lambda loader, node: loader.construct_sequence(node))

ROOT = Path(__file__).resolve().parent.parent
CACHE_MANAGER = ROOT / "scripts" / "cache-manager.sh"
TEMPLATE = ROOT / "templates" / "haf_app_testing.gitlab-ci.yml"
_JOB_ID = "2222"


def _run_template(tmp_path: Path, **extra_env: str) -> "subprocess.CompletedProcess[str]":
    """Runs the template on a builder without cache-manager; the curl stub downloads this checkout's."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    curl = bin_dir / "curl"
    curl.write_text(f'#!/bin/bash\n[[ "$*" == *"/scripts/cache-manager.sh -o "* ]] || exit 22\n'
                    f'cp "{CACHE_MANAGER}" "${{@: -1}}"\n')
    curl.chmod(0o755)
    script = "\n".join(yaml.load(TEMPLATE.read_text(), Loader=_GitLabLoader)[".haf_app_fetch_haf_cache"]["script"])
    absent = str(tmp_path / "absent")
    env = {**os.environ, "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}", "CI_JOB_ID": _JOB_ID,
           "CACHE_MANAGER": str(tmp_path / "cache-manager.sh"),
           "DATA_CACHE_HAF_PREFIX": str(tmp_path / "haf"), "HAF_COMMIT": "key1",
           "CACHE_NFS_PATH": str(tmp_path / "nfs"), "CACHE_LOCAL_PATH": str(tmp_path / "local"),
           "SHARED_BLOCK_LOG_LOCAL": absent, "SHARED_BLOCK_LOG_NFS": absent, **extra_env}
    return subprocess.run(["bash", "-eo", "pipefail", "-c", script], env=env,
                          capture_output=True, text=True, check=False, timeout=60)


@pytest.fixture(name="tree")
def _tree(tmp_path: Path) -> Path:
    """The shared tree as an unfinished extraction leaves it: status already, the rest not yet."""
    tree = tmp_path / "haf_key1"
    (tree / "datadir").mkdir(parents=True)
    (tree / "datadir" / "status").write_text("0\n")
    (tree / ".extraction_started").touch()
    return tree


@pytest.fixture(name="stored_cache")
def _stored_cache(tmp_path: Path) -> None:
    source = tmp_path / "source" / "datadir"
    source.mkdir(parents=True)
    (source / "status").write_text("0\n")
    (source / "state").write_text("payload\n")
    (tmp_path / "local").mkdir()
    (tmp_path / "nfs" / "haf").mkdir(parents=True)
    for tar_path in (tmp_path / "local" / "haf_key1.tar", tmp_path / "nfs" / "haf" / "key1.tar"):
        with tarfile.open(tar_path, "w") as tar:
            tar.add(source, "./datadir")


@pytest.fixture(name="extraction_holder")
def _extraction_holder(tree: Path) -> Iterator["subprocess.Popen[str]"]:
    """Another job's get: holds the tree's lock, completes the tree in 2 s, then releases."""
    finish = f'sleep 2; echo other > "{tree}/datadir/state"; touch "{tree}/.extraction_complete"'
    with subprocess.Popen(["flock", "-x", f"{tree}.lock", "-c", f"echo held; {finish}"],
                          stdout=subprocess.PIPE, text=True) as holder:
        assert holder.stdout is not None
        assert holder.stdout.readline() == "held\n"
        yield holder
        holder.kill()


def test_complete_tree_is_a_hit_and_registers_the_job(tmp_path: Path, tree: Path) -> None:
    (tree / ".extraction_complete").touch()

    result = _run_template(tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "Local HAF cache found" in result.stdout
    assert (tree / "consumers" / _JOB_ID).is_file()


@pytest.mark.usefixtures("stored_cache")
def test_tree_being_extracted_is_waited_for(
        tmp_path: Path, tree: Path, extraction_holder: "subprocess.Popen[str]") -> None:
    result = _run_template(tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert extraction_holder.poll() == 0
    assert "Local HAF cache found" not in result.stdout
    assert (tree / "datadir" / "state").read_text() == "other\n"
    assert (tree / "consumers" / _JOB_ID).is_file()


@pytest.mark.usefixtures("stored_cache")
def test_timed_out_wait_fails_naming_the_other_job(
        tmp_path: Path, tree: Path, extraction_holder: "subprocess.Popen[str]") -> None:
    result = _run_template(tmp_path, CACHE_EXTRACT_LOCK_TIMEOUT="1")

    assert result.returncode == 1, result.stdout + result.stderr
    assert extraction_holder.poll() is None
    assert f"another job is still extracting the HAF cache into {tree}" in result.stdout
    assert "Failed to fetch" not in result.stdout


@pytest.mark.usefixtures("stored_cache")
def test_interrupted_extraction_is_replaced(tmp_path: Path, tree: Path) -> None:
    result = _run_template(tmp_path)

    assert result.returncode == 0, result.stdout + result.stderr
    assert (tree / "datadir" / "state").read_text() == "payload\n"
    assert (tree / "consumers" / _JOB_ID).is_file()


def test_unusable_tree_without_a_stored_cache_fails(tmp_path: Path, tree: Path) -> None:
    (tmp_path / "nfs").mkdir()

    result = _run_template(tmp_path)

    assert result.returncode == 1, result.stdout + result.stderr
    assert "Failed to fetch HAF replay data" in result.stdout
    assert not (tree / "consumers").exists()
