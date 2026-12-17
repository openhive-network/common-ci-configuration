"""scripts/bash/npm-helpers/npm_generate_version.sh: which tag a version is based on.

A tag pipeline (COMMIT_TAG set) has to build its own tag even when another tag
of the repository has a newer creatordate; a branch pipeline keeps taking the
newest tag. The script runs in a clone of a scratch repository whose older
commit carries the tag being built and whose newer commit carries a lightweight
release-candidate tag. jq is stubbed: the version is read from the env file the
script writes.
"""

import os
import subprocess
from pathlib import Path
from typing import Dict

import pytest

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "bash" / "npm-helpers" / "npm_generate_version.sh"


def _git(cwd: Path, env: Dict[str, str], *args: str, date: str = "") -> None:
    if date:
        env = {**env, "GIT_COMMITTER_DATE": date, "GIT_AUTHOR_DATE": date}
    subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True)


@pytest.fixture(name="env")
def _env(tmp_path: Path) -> Dict[str, str]:
    home = tmp_path / "home"
    home.mkdir()
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "jq").write_text("#!/bin/sh\n")
    (tools / "jq").chmod(0o755)
    return {**os.environ, "HOME": str(home), "PATH": f"{tools}:{os.environ['PATH']}",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}


def _project(tmp_path: Path, env: Dict[str, str], built_tag: str, annotated: bool, npm: bool) -> Path:
    """A clone whose HEAD is built_tag's commit, with a lightweight tag on a newer commit."""
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, env, "init", "-q", "-b", "develop")
    if npm:
        (origin / "package.json").write_text('{"name": "x"}\n')
    else:
        (origin / "README").write_text("x\n")
    _git(origin, env, "add", ".")
    _git(origin, env, "commit", "-q", "-m", "release", date="2026-12-01T10:00:00Z")
    if annotated:
        _git(origin, env, "tag", "-a", "-m", built_tag, built_tag, date="2026-12-01T10:00:00Z")
    else:
        _git(origin, env, "tag", built_tag)
    _git(origin, env, "commit", "-q", "--allow-empty", "-m", "next", date="2026-12-10T10:00:00Z")
    _git(origin, env, "tag", "1.28.11-rc0")
    project = tmp_path / "project"
    _git(tmp_path, env, "clone", "-q", str(origin), str(project))
    _git(project, env, "checkout", "-q", "--detach", built_tag)
    return project


def _version(project: Path, env: Dict[str, str], protected: str, commit_tag: str) -> Dict[str, str]:
    subprocess.run(["bash", str(SCRIPT), str(project), "registry.example", "@hiveio", "wax", protected, commit_tag],
                   cwd=project, env=env, check=True, capture_output=True, text=True)
    lines = (project / "built_package_version_info.env").read_text().splitlines()
    return dict(line.split("=", 1) for line in lines)


@pytest.mark.parametrize("built_tag, annotated, npm, expected", [
    ("1.28.10", False, True, "1.28.10"),
    ("1.28.10", True, True, "1.28.10"),
    ("v1.28.10", True, True, "1.28.10"),
    ("1.28.10-wax-", False, True, "1.28.10"),
    ("release-1.28.10", False, False, "release-1.28.10"),
], ids=["lightweight", "annotated", "v-prefixed", "project-suffix", "non-npm"])
def test_tag_pipeline_builds_its_own_tag_not_the_newest(
        tmp_path: Path, env: Dict[str, str], built_tag: str, annotated: bool, npm: bool, expected: str) -> None:
    project = _project(tmp_path, env, built_tag, annotated, npm)
    info = _version(project, env, "true", built_tag)
    assert (info["BUILT_PACKAGE_VERSION"], info["BUILT_PACKAGE_DIST_TAG"]) == (expected, "latest")


def test_tag_that_is_no_version_falls_back_to_the_newest_tag(tmp_path: Path, env: Dict[str, str]) -> None:
    project = _project(tmp_path, env, "release", False, True)
    assert _version(project, env, "true", "release")["BUILT_PACKAGE_VERSION"] == "1.28.11-rc0"


def test_branch_pipeline_takes_the_newest_tag(tmp_path: Path, env: Dict[str, str]) -> None:
    project = _project(tmp_path, env, "1.28.10", True, True)
    info = _version(project, env, "true", "")
    assert (info["BUILT_PACKAGE_VERSION"], info["BUILT_PACKAGE_DIST_TAG"]) == (
        "1.28.11-rc0-stable.261201100000", "stable")
