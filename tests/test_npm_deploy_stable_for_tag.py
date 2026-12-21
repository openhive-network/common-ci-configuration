"""`.npm_deploy_package_template`: a tag pipeline also moves the dist-tag `stable`.

A tag on a commit of the default branch publishes `<tag>` (as before) and
`<tag>-stable.<commit time>` with dist-tag `stable`; a tag off the default branch
publishes only `<tag>`. The template's script runs as GitLab's bash shell runs it,
in a shallow clone of a scratch repository, against a fake `npm_publish.sh` that
keeps a registry file and, like the real one, skips a version already in it. jq
is faked for the filters the script uses (the test image has none).
"""

import os
import subprocess
from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "templates" / "npm_projects.gitlab-ci.yml"
HELPERS = "/home/emscripten/scripts/"

FAKE_PUBLISH = """#!/usr/bin/env python3
import json, os, sys
pkg = json.load(open(os.path.join(sys.argv[1], "package.json")))
registry = os.environ["FAKE_REGISTRY"]
published = open(registry).read().splitlines() if os.path.exists(registry) else []
if any(line.split()[0] == pkg["version"] for line in published):
    print("Package already published")
else:
    with open(registry, "a") as out:
        out.write(f"{pkg['version']} {pkg['publishConfig']['tag']}\\n")
"""

FAKE_JQ = """#!/usr/bin/env python3
import json, sys
args = sys.argv[1:]
variables = {}
while args[0].startswith("-"):
    if args[0] == "--arg":
        variables[args[1]] = args[2]
        args = args[3:]
    else:
        args = args[1:]
expr, path = args
pkg = json.load(open(path))
if expr == ".version":
    print(pkg["version"])
elif expr == '.version = $version | .publishConfig.tag = "stable"':
    pkg["version"] = variables["version"]
    pkg.setdefault("publishConfig", {})["tag"] = "stable"
    print(json.dumps(pkg))
else:
    sys.exit(f"fake jq: unsupported filter {expr}")
"""

TAG_COMMIT_DATE = "2026-12-12T04:41:47Z"


class _Reference(List[Any]):
    """A GitLab `!reference [job, key, ...]` path."""


_Loader: Any = type("_Loader", (yaml.SafeLoader,), {})
_Loader.add_constructor("!reference", lambda loader, node: _Reference(loader.construct_sequence(node)))


def _deploy_script(helpers: Path) -> str:
    job = yaml.load(TEMPLATE.read_text(), Loader=_Loader)[".npm_deploy_package_template"]
    return "\n".join(job["script"]).replace(HELPERS, f"{helpers}/")


def _git(cwd: Path, env: Dict[str, str], *args: str, date: str = "") -> str:
    if date:
        env = {**env, "GIT_COMMITTER_DATE": date, "GIT_AUTHOR_DATE": date}
    return subprocess.run(["git", *args], cwd=cwd, env=env, check=True, capture_output=True,
                          text=True).stdout.strip()


@pytest.fixture(name="env")
def _env(tmp_path: Path) -> Dict[str, str]:
    home = tmp_path / "home"
    home.mkdir()
    tools = tmp_path / "tools"
    tools.mkdir()
    for name, body in (("jq", FAKE_JQ), ("npm_publish.sh", FAKE_PUBLISH)):
        (tools / name).write_text(body)
        (tools / name).chmod(0o755)
    return {**os.environ, "HOME": str(home), "PATH": f"{tools}:{os.environ['PATH']}",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t",
            "FAKE_REGISTRY": str(tmp_path / "registry")}


def _origin(tmp_path: Path, env: Dict[str, str]) -> Path:
    """develop: release (tagged 1.28.11), then a later commit; a side branch tagged 1.29.0."""
    origin = tmp_path / "origin"
    origin.mkdir()
    _git(origin, env, "init", "-q", "-b", "develop")
    (origin / "package.json").write_text('{"name": "x"}\n')
    _git(origin, env, "add", ".")
    _git(origin, env, "commit", "-q", "-m", "release", date=TAG_COMMIT_DATE)
    _git(origin, env, "tag", "1.28.11")
    _git(origin, env, "commit", "-q", "--allow-empty", "-m", "later", date="2026-12-20T10:00:00Z")
    _git(origin, env, "checkout", "-q", "-b", "side", "1.28.11")
    _git(origin, env, "commit", "-q", "--allow-empty", "-m", "off develop", date="2026-12-14T10:00:00Z")
    _git(origin, env, "tag", "1.29.0")
    _git(origin, env, "checkout", "-q", "develop")
    return origin


def _deploy(tmp_path: Path, env: Dict[str, str], origin: Path, tag: str,
            shell_opts: str = "set -eo pipefail") -> "subprocess.CompletedProcess[str]":
    """Run the deploy job of tag's pipeline in a shallow clone holding the unpacked tag build."""
    project = tmp_path / "project"
    if not project.exists():
        _git(tmp_path, env, "clone", "-q", "--depth", "1", "--branch", tag, f"file://{origin}", str(project))
    (project / "package.json").write_text(
        f'{{"name": "@hiveio/x", "version": "{tag}", "publishConfig": {{"tag": "latest"}}}}\n')
    ci_env = {**env, "CI_PROJECT_DIR": str(project), "SOURCE_DIR": str(project), "CI_COMMIT_TAG": tag,
              "CI_COMMIT_REF_PROTECTED": "true", "CI_DEFAULT_BRANCH": "develop",
              "CI_COMMIT_SHA": _git(project, env, "rev-parse", "HEAD"),
              "NPM_REGISTRY_URL": "registry.example/", "NPM_PACKAGE_SCOPE": "@hiveio", "NPM_PUBLISH_TOKEN": "t"}
    return subprocess.run(["bash", "-c", f"{shell_opts}\n{_deploy_script(tmp_path / 'tools')}"],
                          cwd=project, env=ci_env, capture_output=True, text=True, check=False)


def _registry(tmp_path: Path) -> List[str]:
    registry = tmp_path / "registry"
    return registry.read_text().splitlines() if registry.exists() else []


@pytest.mark.parametrize("shell_opts", ["set -eo pipefail", "set +e +o pipefail"])
def test_tag_on_default_branch_also_publishes_stable(tmp_path: Path, env: Dict[str, str], shell_opts: str) -> None:
    proc = _deploy(tmp_path, env, _origin(tmp_path, env), "1.28.11", shell_opts)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _registry(tmp_path) == ["1.28.11 latest", "1.28.11-stable.261212044147 stable"]
    assert "publishing 1.28.11-stable.261212044147 with dist-tag stable" in proc.stdout


def test_tag_off_default_branch_leaves_stable_alone(tmp_path: Path, env: Dict[str, str]) -> None:
    proc = _deploy(tmp_path, env, _origin(tmp_path, env), "1.29.0")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _registry(tmp_path) == ["1.29.0 latest"]
    assert "1.29.0 on develop: no - dist-tag stable left unchanged" in proc.stdout


def test_retried_tag_pipeline_skips_both_published_versions(tmp_path: Path, env: Dict[str, str]) -> None:
    origin = _origin(tmp_path, env)
    assert _deploy(tmp_path, env, origin, "1.28.11").returncode == 0
    proc = _deploy(tmp_path, env, origin, "1.28.11")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _registry(tmp_path) == ["1.28.11 latest", "1.28.11-stable.261212044147 stable"]
    assert proc.stdout.count("Package already published") == 2


def test_undecidable_reachability_skips_stable_without_failing(tmp_path: Path, env: Dict[str, str]) -> None:
    origin = _origin(tmp_path, env)
    _git(origin, env, "branch", "-m", "develop", "main")
    proc = _deploy(tmp_path, env, origin, "1.28.11")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert _registry(tmp_path) == ["1.28.11 latest"]
    assert "1.28.11 on develop: unknown (fetching develop failed) - dist-tag stable left unchanged" in proc.stdout
