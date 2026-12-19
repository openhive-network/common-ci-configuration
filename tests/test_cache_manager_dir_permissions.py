"""cache-manager put: the NFS cache directories it creates are usable by every job UID,
a directory it cannot make world-accessible fails the put instead of being ignored, the LRU
index lives in its own world-writable directory and an LRU update it cannot make is reported
(exit 3), and a cache root that is not marked as the shared store is warned about."""

import os
import shutil
import stat
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
CACHE_MANAGER = ROOT / "scripts" / "cache-manager.sh"


def _put(tmp_path: Path, extra_path: str = "") -> "subprocess.CompletedProcess[str]":
    source = tmp_path / "source"
    source.mkdir(exist_ok=True)
    (source / "data").write_text("payload\n")
    path = f"{extra_path}{os.pathsep}{os.environ['PATH']}" if extra_path else os.environ["PATH"]
    env = {**os.environ, "PATH": path,
           "CACHE_NFS_PATH": str(tmp_path / "nfs"), "CACHE_LOCAL_PATH": str(tmp_path / "local")}
    # umask 077 is what a root CI job runs with
    return subprocess.run(
        ["bash", "-c", 'umask 077 && exec bash "$0" put myapp key1 "$1"', str(CACHE_MANAGER), str(source)],
        env=env, capture_output=True, text=True, check=False,
    )


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def _fake_tools(tmp_path: Path, tools: "dict[str, str]") -> str:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for tool, body in tools.items():
        (bin_dir / tool).write_text(f"#!/bin/sh\n{body}\n")
        (bin_dir / tool).chmod(0o755)
    return str(bin_dir)


def test_put_under_restrictive_umask_leaves_every_cache_dir_world_accessible(tmp_path: Path) -> None:
    (tmp_path / "nfs").mkdir()
    (tmp_path / "local").mkdir()

    result = _put(tmp_path)

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "nfs" / "myapp" / "key1.tar").is_file()
    assert _mode(tmp_path / "nfs" / "myapp") == 0o777
    assert _mode(tmp_path / "nfs" / "myapp" / "key1") == 0o777
    assert _mode(tmp_path / "nfs" / ".lru") == 0o777
    assert (tmp_path / "nfs" / ".lru" / "index").read_text().split("|")[1] == "myapp/key1\n"
    assert not (tmp_path / "nfs" / ".lru_index").exists()
    assert not (tmp_path / "nfs" / ".global_lock").exists()


def test_put_reports_a_stored_but_unindexed_cache_when_the_lru_dir_cannot_be_created(tmp_path: Path) -> None:
    (tmp_path / "nfs").mkdir()
    (tmp_path / "local").mkdir()
    # Stand in for a root-owned 755 cache root: nothing new can be created directly in it
    real_mkdir = shutil.which("mkdir")
    bin_dir = _fake_tools(tmp_path, {
        "mkdir": f'case "$*" in */.lru) echo "mkdir: Permission denied" >&2; exit 1;; esac; exec {real_mkdir} "$@"',
        "sudo": "exit 1",
    })

    result = _put(tmp_path, bin_dir)

    assert result.returncode == 3, result.stderr
    assert (tmp_path / "nfs" / "myapp" / "key1.tar").is_file()
    assert f"ERROR: LRU index not updated for myapp/key1: {tmp_path / 'nfs' / '.lru'} must exist" in result.stderr


def test_put_on_local_storage_warns_unless_it_is_marked_as_the_shared_store(tmp_path: Path) -> None:
    (tmp_path / "nfs").mkdir()
    (tmp_path / "local").mkdir()

    unmarked = _put(tmp_path)
    (tmp_path / "nfs" / ".shared_cache_root").touch()
    marked = _put(tmp_path)

    assert unmarked.returncode == 0, unmarked.stderr
    assert "caches stored here are NOT shared with other builders" in unmarked.stderr
    assert marked.returncode == 0, marked.stderr
    assert "NOT shared" not in marked.stderr


def test_put_on_nfs_client_pushes_a_local_tar_left_by_an_earlier_failed_push(tmp_path: Path) -> None:
    (tmp_path / "nfs").mkdir()
    (tmp_path / "local").mkdir()
    (tmp_path / "local" / "myapp_key1.tar").write_bytes(b"earlier tar\n")
    # Make CACHE_NFS_PATH look like an NFS mount
    real_stat = shutil.which("stat")
    bin_dir = _fake_tools(tmp_path, {
        "mountpoint": "exit 0",
        "stat": f'if [ "$1" = "-f" ]; then echo nfs; exit 0; fi; exec {real_stat} "$@"',
    })

    result = _put(tmp_path, bin_dir)

    assert result.returncode == 0, result.stderr
    assert (tmp_path / "nfs" / "myapp" / "key1.tar").read_bytes() == b"earlier tar\n"


def test_put_fails_when_cache_type_dir_cannot_be_made_world_accessible(tmp_path: Path) -> None:
    (tmp_path / "nfs" / "myapp").mkdir(parents=True)
    (tmp_path / "nfs" / "myapp").chmod(0o700)
    (tmp_path / "local").mkdir()
    # Stand in for a directory owned by another UID: neither chmod nor sudo chmod succeeds
    bin_dir = _fake_tools(tmp_path, {"chmod": "exit 1", "sudo": "exit 1"})

    result = _put(tmp_path, bin_dir)

    assert result.returncode != 0
    assert f"Cache directory {tmp_path / 'nfs' / 'myapp'} is not world-accessible (mode 700" in result.stderr
    assert not (tmp_path / "nfs" / "myapp" / "key1.tar").exists()
