"""scripts/python/pypi-publish.py: the PyPI publisher, against a fake GitLab, a fake PyPI and a fake uploader.

Nothing here touches the network: GitLab (tags, pipelines, jobs, artifacts),
PyPI's JSON API and `uv publish` are replaced by in-memory stand-ins with the
same methods.
"""

import hashlib
import importlib.util
import io
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
import warnings
import zipfile
from pathlib import Path
from types import ModuleType
from typing import Any, Dict, List, NamedTuple, Optional, Sequence, Tuple

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "python" / "pypi-publish.py"


def _load(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


publish = _load("pypi_publish", SCRIPT)

# The release under test, and the alias a project with its own numbering carries for it.
RELEASE = "1.5.0"
ALIAS = "ccc-alias-1.5.0"
# alpha follows the release numbering (tag 1.5.0); beta numbers its releases itself (tag 2.0.0 + the alias).
ALPHA = publish.Package("hiveio-alpha", "hive/alpha", ("build_wheel",), "dist")
BETA = publish.Package("hiveio-beta.lib", "hive/beta", ("build_wheel: [3.12]", "build_wheel: [3.14]"), "python/dist")
PACKAGES = [ALPHA, BETA]
ALPHA_WHEEL = "hiveio_alpha-1.5.0-py3-none-any.whl"
BETA_WHEELS = ("hiveio_beta_lib-2.0.0-cp312-cp312-manylinux_2_28_x86_64.whl", "hiveio_beta_lib-2.0.0-cp314-cp314-manylinux_2_28_x86_64.whl")
ALPHA_JOBS = {"build_wheel": {f"dist/{ALPHA_WHEEL}": b"alpha", "build_wheel.env": b"x"}}
BETA_JOBS = {"build_wheel: [3.12]": {f"python/dist/{BETA_WHEELS[0]}": b"beta312", f"python/other/{BETA_WHEELS[0]}": b"elsewhere"},
             "build_wheel: [3.14]": {f"python/dist/{BETA_WHEELS[1]}": b"beta314"}}
# shaped like a PyPI token, but not one
FAKE_TOKEN = "pypi-" + "AgEIcHlwaS5vcmcCJGZha2UtdG9rZW4tZm9yLXRlc3Rz" * 3
# in the job (GitLab gives it a job token) ...
TRIAL = {"CI_COMMIT_TAG": RELEASE, "CI_JOB_TOKEN": "job-token"}
PUBLISHING = {**TRIAL, "CI_COMMIT_REF_PROTECTED": "true", "PUBLISH_PYPI_TOKEN": FAKE_TOKEN}
# ... and outside one, as scripts/bash/pypi-publish.sh sets it from the call and the checkout
THIS = "hive/common-ci-configuration"
BY_HAND_TRIAL = {"CI_COMMIT_TAG": RELEASE, "GITLAB_TOKEN": "personal-token", "CI_PROJECT_PATH": THIS}
BY_HAND = {**BY_HAND_TRIAL, "CI_COMMIT_SHA": hashlib.sha256(b"ccc").hexdigest()[:40], "PUBLISH_PYPI_TOKEN": FAKE_TOKEN}


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _commit(text: str) -> str:
    return _sha(text.encode())[:40]


def _archive(files: Dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle:
        for name, data in files.items():
            bundle.writestr(name, data)
    return buffer.getvalue()


class FakeGitLab:
    """GitLab with the methods of publish.GitLab, holding projects in memory."""

    def __init__(self) -> None:
        self.project_tags: Dict[str, List[Dict[str, Any]]] = {}
        self.project_pipelines: Dict[str, List[Dict[str, Any]]] = {}
        self.pipeline_jobs: Dict[int, List[Dict[str, Any]]] = {}
        self.job_artifacts: Dict[int, bytes] = {}
        self.downloads: List[int] = []
        self.branches: Dict[str, List[str]] = {}  # commit -> branches; a commit not listed is in the default branch
        self._next = 100

    def _number(self) -> int:
        self._next += 1
        return self._next

    def add_tag(self, project: str, name: str, commit: str, protected: bool = True) -> None:
        self.project_tags.setdefault(project, []).append({"name": name, "protected": protected, "commit": {"id": commit}})

    def add_pipeline(self, project: str, ref: str, commit: str, files: Dict[str, Dict[str, bytes]],  # pylint: disable=R0913,R0917
                     for_tag: bool = True, status: str = "success", expired: bool = False) -> int:
        """A pipeline of `ref` at `commit`; `files` maps each job name to its artifacts."""
        pipeline = self._number()
        self.project_pipelines.setdefault(project, []).append(
            {"id": pipeline, "ref": ref, "sha": commit, "tag": for_tag, "status": "success", "web_url": f"https://gitlab.example/{project}/-/pipelines/{pipeline}"})
        for job_name, content in files.items():
            job = self._number()
            self.pipeline_jobs.setdefault(pipeline, []).append({
                "id": job, "name": job_name, "status": status, "ref": ref, "tag": for_tag, "pipeline": {"id": pipeline},
                "artifacts_expire_at": "2026-01-08T00:00:00Z",
                "artifacts": [{"file_type": "trace"}] + ([] if expired else [{"file_type": "archive"}])})
            if not expired:
                self.job_artifacts[job] = _archive(content)
        return pipeline

    def job(self, pipeline: int, name: str) -> Dict[str, Any]:
        return next(job for job in self.pipeline_jobs[pipeline] if job["name"] == name)

    def tags(self, project: str) -> List[Dict[str, Any]]:
        return list(self.project_tags.get(project, []))

    def tag(self, project: str, name: str) -> Optional[Dict[str, Any]]:
        return next((tag for tag in self.project_tags.get(project, []) if tag["name"] == name), None)

    def default_branch(self, project: str) -> str:
        del project
        return "develop"

    def branches_with(self, project: str, commit: str) -> List[str]:
        del project
        return self.branches.get(commit, ["develop", "some/branch"])

    def pipelines(self, project: str, ref: str) -> List[Dict[str, Any]]:
        # like GitLab's list: no `tag` field, and a branch of the same name is listed too
        found = [{key: value for key, value in pipeline.items() if key != "tag"}
                 for pipeline in self.project_pipelines.get(project, []) if pipeline["ref"] == ref]
        return sorted(found, key=lambda pipeline: pipeline["id"], reverse=True)

    def pipeline(self, project: str, pipeline: int) -> Optional[Dict[str, Any]]:
        return next((one for one in self.project_pipelines.get(project, []) if one["id"] == pipeline), None)

    def jobs(self, project: str, pipeline: int) -> List[Dict[str, Any]]:
        del project
        return self.pipeline_jobs.get(pipeline, [])

    def artifacts(self, project: str, job: int) -> Optional[bytes]:
        del project
        self.downloads.append(job)
        return self.job_artifacts.get(job)


class FakeIndex:
    """PyPI: (name, version) -> {file name: sha256}."""

    def __init__(self, content: Optional[Dict[Tuple[str, str], Dict[str, str]]] = None, visible_after: int = 0,
                 failing_reads: int = 0) -> None:
        self.content = content if content is not None else {}
        self.visible_after, self.failing_reads = visible_after, failing_reads
        self.reads = 0

    def files(self, name: str, version: str) -> Dict[str, str]:
        self.reads += 1
        if self.reads <= self.failing_reads:
            raise publish.PublishError(f"cannot read {name} {version} from pypi.org: HTTP 503")
        if self.reads <= self.visible_after:
            return {}
        wanted = publish.normalized_name(name)  # PyPI serves a project under any spelling of its name
        return {file: digest for (project, release), files in self.content.items()
                if publish.normalized_name(project) == wanted and release == version for file, digest in files.items()}


class FakeUploader:
    """Stands in for `uv publish`: records each call and puts the file on the index."""

    def __init__(self, index_content: Dict[Tuple[str, str], Dict[str, str]], fail_on: str = "", corrupt: str = "") -> None:
        self.content, self.fail_on, self.corrupt = index_content, fail_on, corrupt
        self.uploaded: List[Tuple[str, str]] = []

    def __call__(self, path: Path, token: str) -> Tuple[bool, str]:
        self.uploaded.append((path.name, token))
        if path.name == self.fail_on:
            return False, "error: upload refused"
        name, version = publish.distribution_of(path.name)
        digest = _sha(b"something else") if path.name == self.corrupt else _sha(path.read_bytes())
        self.content.setdefault((name, version), {})[path.name] = digest
        return True, f"Uploading {path.name} with {token}"


class World(NamedTuple):
    """A fake GitLab with the release in place, and the pipelines its files come from."""
    gitlab: FakeGitLab
    alpha_pipeline: int
    beta_pipeline: int


def _world(alpha: bool = True, beta: bool = True) -> World:
    """alpha tagged 1.5.0; beta tagged 2.0.0 (its own numbering) with the alias on the same commit."""
    gitlab = FakeGitLab()
    alpha_pipeline = beta_pipeline = 0
    if alpha:
        gitlab.add_tag(ALPHA.project, RELEASE, _commit("alpha"))
        alpha_pipeline = gitlab.add_pipeline(ALPHA.project, RELEASE, _commit("alpha"), ALPHA_JOBS)
    if beta:
        gitlab.add_tag(BETA.project, "2.0.0", _commit("beta"))
        gitlab.add_tag(BETA.project, ALIAS, _commit("beta"))
        beta_pipeline = gitlab.add_pipeline(BETA.project, "2.0.0", _commit("beta"), BETA_JOBS)
    return World(gitlab, alpha_pipeline, beta_pipeline)


def _packages_file(tmp_path: Path, packages: Sequence[Any]) -> Path:
    path = tmp_path / "packages.json"
    path.write_text(json.dumps({"packages": [
        {"name": package.name, "project": package.project, "jobs": list(package.jobs), "artifactPath": package.artifact_path}
        for package in packages]}))
    return path


def _run(gitlab: FakeGitLab, tmp_path: Path, environment: Optional[Dict[str, str]] = None,  # pylint: disable=R0913,R0917
         index_content: Optional[Dict[Tuple[str, str], Dict[str, str]]] = None, uploader: Optional[FakeUploader] = None,
         packages: Sequence[Any] = tuple(PACKAGES)) -> Tuple[int, FakeUploader]:
    content = index_content if index_content is not None else {}
    uploader = uploader or FakeUploader(content)
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    services = publish.Services(gitlab, FakeIndex(content), uploader)
    code = publish.run(TRIAL if environment is None else environment, services, _packages_file(tmp_path, packages), work)
    return code, uploader


def _plan(gitlab: FakeGitLab, tmp_path: Path, package: Any = BETA, release: str = RELEASE,
          index_content: Optional[Dict[Tuple[str, str], Dict[str, str]]] = None) -> Any:
    return publish.plan_package(publish.Services(gitlab, FakeIndex(index_content), FakeUploader({})), package, release, tmp_path)


# ---- names and versions -------------------------------------------------------------------------

@pytest.mark.parametrize("left, right", [
    ("1.28.10-rc0", "1.28.10rc0"),
    ("v1.28.10", "1.28.10"),
    ("1.28.10-RC0", "1.28.10rc0"),
    ("2.1.0", "2.1"),
    ("1.0.0-alpha.1", "1.0.0a1"),
    ("1.0.post1", "1.0-1"),
    ("1.28.8.2", "1.28.8.2"),
])
def test_tag_and_file_version_are_compared_after_pep440_normalisation(left: str, right: str) -> None:
    assert publish.same_version(left, right)


@pytest.mark.parametrize("left, right", [
    ("1.28.10", "1.28.11"),
    ("1.28.10-rc0", "1.28.10"),
    ("1.28.10rc0", "1.28.10rc1"),
    ("2.1.0", "2.1.0.dev1"),
    ("ccc-alias-1.28.10", "1.28.10"),
    ("not-a-version", "not-a-version"),
])
def test_different_versions_and_non_versions_never_compare_equal(left: str, right: str) -> None:
    assert not publish.same_version(left, right)


def test_wheel_and_sdist_names_state_distribution_and_version() -> None:
    assert publish.distribution_of("hiveio_wax-2.1.0-cp312-cp312-manylinux_2_28_x86_64.whl") == ("hiveio-wax", "2.1.0")
    assert publish.distribution_of("hiveio_api-1.28.10rc0-1-py3-none-any.whl") == ("hiveio-api", "1.28.10rc0")
    assert publish.distribution_of("hiveio_clive-0.1.0.tar.gz") == ("hiveio-clive", "0.1.0")
    assert publish.distribution_of("build_wheel.env") is None
    assert publish.distribution_of("broken.whl") is None


# ---- which tags stand for the release ------------------------------------------------------------

def test_a_protected_release_tag_is_the_source() -> None:
    source = publish.resolve_source(_world().gitlab, ALPHA.project, RELEASE)
    assert source == publish.Source(RELEASE, RELEASE, _commit("alpha")) and not source.is_alias


def test_an_unprotected_release_tag_is_an_error() -> None:
    gitlab = FakeGitLab()
    gitlab.add_tag(ALPHA.project, RELEASE, _commit("alpha"), protected=False)
    with pytest.raises(publish.PublishError, match=r"tag 1\.5\.0 of hive/alpha is not protected"):
        publish.resolve_source(gitlab, ALPHA.project, RELEASE)


def test_an_unprotected_release_tag_is_not_rescued_by_an_alias() -> None:
    gitlab = _world().gitlab
    gitlab.add_tag(BETA.project, RELEASE, _commit("beta"), protected=False)
    with pytest.raises(publish.PublishError, match=r"tag 1\.5\.0 of hive/beta is not protected"):
        publish.resolve_source(gitlab, BETA.project, RELEASE)


def test_without_the_release_tag_the_alias_points_to_the_version_tag_on_its_commit() -> None:
    source = publish.resolve_source(_world().gitlab, BETA.project, RELEASE)
    assert source == publish.Source(ALIAS, "2.0.0", _commit("beta")) and source.is_alias


def test_the_release_tag_wins_over_an_alias() -> None:
    gitlab = _world().gitlab
    gitlab.add_tag(ALPHA.project, ALIAS, _commit("elsewhere"))
    assert publish.resolve_source(gitlab, ALPHA.project, RELEASE).found == RELEASE


def test_an_unprotected_alias_is_an_error() -> None:
    gitlab = FakeGitLab()
    gitlab.add_tag(BETA.project, "2.0.0", _commit("beta"))
    gitlab.add_tag(BETA.project, ALIAS, _commit("beta"), protected=False)
    with pytest.raises(publish.PublishError, match=r"tag ccc-alias-1\.5\.0 of hive/beta is not protected"):
        publish.resolve_source(gitlab, BETA.project, RELEASE)


def test_an_alias_whose_commit_has_no_other_protected_tag_is_an_error() -> None:
    gitlab = FakeGitLab()
    gitlab.add_tag(BETA.project, ALIAS, _commit("beta"))
    gitlab.add_tag(BETA.project, "2.0.0", _commit("another commit"))
    with pytest.raises(publish.PublishError, match="carries no other protected tag") as caught:
        publish.resolve_source(gitlab, BETA.project, RELEASE)
    assert "unprotected tags there" not in str(caught.value)


def test_an_unprotected_version_tag_on_the_alias_commit_does_not_count_and_is_named() -> None:
    gitlab = FakeGitLab()
    gitlab.add_tag(BETA.project, ALIAS, _commit("beta"))
    gitlab.add_tag(BETA.project, "2.0.0", _commit("beta"), protected=False)
    with pytest.raises(publish.PublishError, match=r"carries no other protected tag.*\(unprotected tags there: 2\.0\.0\)"):
        publish.resolve_source(gitlab, BETA.project, RELEASE)


def test_an_alias_whose_commit_has_two_other_protected_tags_is_ambiguous() -> None:
    gitlab = _world().gitlab
    gitlab.add_tag(BETA.project, "2.0.0-rc5", _commit("beta"))
    with pytest.raises(publish.PublishError, match=r"carries 2 other protected tags \(2\.0\.0, 2\.0\.0-rc5\).*ambiguous"):
        publish.resolve_source(gitlab, BETA.project, RELEASE)


def test_the_alias_of_another_release_on_the_same_commit_is_not_a_version_tag() -> None:
    gitlab = _world().gitlab
    gitlab.add_tag(BETA.project, "ccc-alias-1.4.0", _commit("beta"))
    assert publish.resolve_source(gitlab, BETA.project, RELEASE).version_tag == "2.0.0"
    assert publish.resolve_source(gitlab, BETA.project, "1.4.0").version_tag == "2.0.0"


def test_neither_tag_nor_alias_is_an_error_that_says_how_to_leave_the_package_out() -> None:
    gitlab = FakeGitLab()
    gitlab.add_tag(BETA.project, "2.0.0", _commit("beta"))
    with pytest.raises(publish.PublishError, match=r"hive/beta has neither tag 1\.5\.0 nor tag ccc-alias-1\.5\.0.*remove the package"):
        publish.resolve_source(gitlab, BETA.project, RELEASE)


def test_a_version_tag_that_is_not_a_version_is_an_error(tmp_path: Path) -> None:
    gitlab = FakeGitLab()
    gitlab.add_tag(BETA.project, "stable", _commit("beta"))
    gitlab.add_tag(BETA.project, ALIAS, _commit("beta"))
    assert _plan(gitlab, tmp_path).errors == ["tag stable of hive/beta is not a version (PEP 440)"]


# ---- the files come from the version tag's pipeline ------------------------------------------------

def test_the_files_of_an_alias_come_from_the_version_tags_pipeline_never_from_the_aliass(tmp_path: Path) -> None:
    world = _world()
    # the alias has a pipeline too: newer, same commit, same job names, other content
    alias_pipeline = world.gitlab.add_pipeline(BETA.project, ALIAS, _commit("beta"), {
        "build_wheel: [3.12]": {f"python/dist/{BETA_WHEELS[0]}": b"from the alias"},
        "build_wheel: [3.14]": {f"python/dist/{BETA_WHEELS[1]}": b"from the alias"}})
    plan = _plan(world.gitlab, tmp_path)
    assert plan.errors == [] and plan.pipeline["id"] == world.beta_pipeline != alias_pipeline
    assert [(item.name, item.sha256) for item in plan.files] == [(BETA_WHEELS[0], _sha(b"beta312")), (BETA_WHEELS[1], _sha(b"beta314"))]
    alias_jobs = {job["id"] for job in world.gitlab.pipeline_jobs[alias_pipeline]}
    assert world.gitlab.downloads and not alias_jobs & set(world.gitlab.downloads)


def test_an_alias_without_a_pipeline_of_the_version_tag_is_an_error_even_if_the_alias_has_one(tmp_path: Path) -> None:
    gitlab = FakeGitLab()
    gitlab.add_tag(BETA.project, "2.0.0", _commit("beta"))
    gitlab.add_tag(BETA.project, ALIAS, _commit("beta"))
    gitlab.add_pipeline(BETA.project, ALIAS, _commit("beta"), BETA_JOBS)
    plan = _plan(gitlab, tmp_path)
    assert len(plan.errors) == 1 and "hive/beta has no pipeline of tag 2.0.0 at the tag's commit" in plan.errors[0]
    assert gitlab.downloads == []


def test_file_versions_of_an_alias_must_equal_the_version_tag_not_the_release(tmp_path: Path) -> None:
    gitlab = FakeGitLab()
    gitlab.add_tag(BETA.project, "2.0.0", _commit("beta"))
    gitlab.add_tag(BETA.project, ALIAS, _commit("beta"))
    named_after_release = "hiveio_beta_lib-1.5.0-cp312-cp312-manylinux_2_28_x86_64.whl"
    gitlab.add_pipeline(BETA.project, "2.0.0", _commit("beta"), {
        "build_wheel: [3.12]": {f"python/dist/{named_after_release}": b"beta312"},
        "build_wheel: [3.14]": {f"python/dist/{BETA_WHEELS[1]}": b"beta314"}})
    assert _plan(gitlab, tmp_path).errors == [f"{named_after_release} has version 1.5.0, not the version of tag 2.0.0"]


def test_file_version_must_equal_the_release_tag(tmp_path: Path) -> None:
    gitlab = FakeGitLab()
    gitlab.add_tag(ALPHA.project, RELEASE, _commit("alpha"))
    gitlab.add_pipeline(ALPHA.project, RELEASE, _commit("alpha"), {"build_wheel": {"dist/hiveio_alpha-1.5.1-py3-none-any.whl": b"alpha"}})
    assert _plan(gitlab, tmp_path, ALPHA).errors == ["hiveio_alpha-1.5.1-py3-none-any.whl has version 1.5.1, not the version of tag 1.5.0"]


def test_a_prerelease_tag_matches_its_normalised_file_version(tmp_path: Path) -> None:
    gitlab = FakeGitLab()
    gitlab.add_tag(ALPHA.project, "1.5.0-rc0", _commit("alpha"))
    gitlab.add_pipeline(ALPHA.project, "1.5.0-rc0", _commit("alpha"), {"build_wheel": {"dist/hiveio_alpha-1.5.0rc0-py3-none-any.whl": b"alpha"}})
    plan = _plan(gitlab, tmp_path, ALPHA, release="1.5.0-rc0")
    assert plan.errors == [] and plan.files[0].result == publish.TO_UPLOAD


def test_a_file_of_another_distribution_in_the_artifact_path_is_an_error(tmp_path: Path) -> None:
    gitlab = FakeGitLab()
    gitlab.add_tag(ALPHA.project, RELEASE, _commit("alpha"))
    gitlab.add_pipeline(ALPHA.project, RELEASE, _commit("alpha"), {
        "build_wheel": {f"dist/{ALPHA_WHEEL}": b"alpha", "dist/hiveio_other-1.5.0-py3-none-any.whl": b"other"}})
    assert _plan(gitlab, tmp_path, ALPHA).errors == ["hiveio_other-1.5.0-py3-none-any.whl is not a file of hiveio-alpha"]


def test_only_wheels_and_sdists_directly_in_the_artifact_path_are_taken(tmp_path: Path) -> None:
    gitlab = FakeGitLab()
    gitlab.add_tag(ALPHA.project, RELEASE, _commit("alpha"))
    gitlab.add_pipeline(ALPHA.project, RELEASE, _commit("alpha"), {"build_wheel": {
        f"dist/{ALPHA_WHEEL}": b"wheel", "dist/hiveio_alpha-1.5.0.tar.gz": b"sdist", "dist/notes.txt": b"no", "dist/.gitignore": b"no",
        f"dist/sub/{ALPHA_WHEEL}": b"no", f"other/dist/{ALPHA_WHEEL}": b"no", f"{ALPHA_WHEEL}": b"no", "build_wheel.env": b"no"}})
    plan = _plan(gitlab, tmp_path, ALPHA)
    assert plan.errors == []
    assert [(item.name, item.sha256) for item in plan.files] == [(ALPHA_WHEEL, _sha(b"wheel")), ("hiveio_alpha-1.5.0.tar.gz", _sha(b"sdist"))]
    assert all(item.path.read_bytes() in (b"wheel", b"sdist") for item in plan.files)


def test_artifacts_without_a_distribution_file_are_an_error(tmp_path: Path) -> None:
    gitlab = FakeGitLab()
    gitlab.add_tag(ALPHA.project, RELEASE, _commit("alpha"))
    gitlab.add_pipeline(ALPHA.project, RELEASE, _commit("alpha"), {"build_wheel": {"build_wheel.env": b"x", f"elsewhere/{ALPHA_WHEEL}": b"x"}})
    assert "have no wheel or sdist in dist/" in _plan(gitlab, tmp_path, ALPHA).errors[0]


def test_an_archive_holding_a_file_name_twice_is_an_error(tmp_path: Path) -> None:
    world = _world()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as bundle, warnings.catch_warnings():
        warnings.simplefilter("ignore", UserWarning)
        bundle.writestr(f"dist/{ALPHA_WHEEL}", b"one")
        bundle.writestr(f"dist/{ALPHA_WHEEL}", b"two")
    world.gitlab.job_artifacts[world.gitlab.job(world.alpha_pipeline, "build_wheel")["id"]] = buffer.getvalue()
    plan = _plan(world.gitlab, tmp_path, ALPHA)
    assert len(plan.errors) == 1 and f"hold {ALPHA_WHEEL} twice" in plan.errors[0] and plan.files == []


def test_two_jobs_building_the_same_file_name_with_different_content_is_an_error(tmp_path: Path) -> None:
    gitlab = FakeGitLab()
    gitlab.add_tag(BETA.project, RELEASE, _commit("beta"))
    gitlab.add_pipeline(BETA.project, RELEASE, _commit("beta"), {
        "build_wheel: [3.12]": {"python/dist/hiveio_beta_lib-1.5.0-py3-none-any.whl": b"one"},
        "build_wheel: [3.14]": {"python/dist/hiveio_beta_lib-1.5.0-py3-none-any.whl": b"two"}})
    assert "built hiveio_beta_lib-1.5.0-py3-none-any.whl with different content" in _plan(gitlab, tmp_path).errors[0]


# ---- the jobs of the version tag's pipeline --------------------------------------------------------

def test_a_job_missing_from_the_tag_pipeline_is_an_error(tmp_path: Path) -> None:
    gitlab = FakeGitLab()
    gitlab.add_tag(BETA.project, RELEASE, _commit("beta"))
    pipeline = gitlab.add_pipeline(BETA.project, RELEASE, _commit("beta"), {"build_wheel: [3.12]": BETA_JOBS["build_wheel: [3.12]"]})
    plan = _plan(gitlab, tmp_path)
    assert plan.errors == [f"pipeline {pipeline} of tag 1.5.0 of hive/beta has 0 jobs named 'build_wheel: [3.14]' built from the tag"]
    assert plan.files == [], "one missing job leaves the package without files"


def test_a_job_that_belongs_to_another_pipeline_or_ref_is_not_accepted(tmp_path: Path) -> None:
    for field, value in (("pipeline", {"id": 1}), ("ref", "develop"), ("tag", False)):
        world = _world()
        world.gitlab.job(world.alpha_pipeline, "build_wheel")[field] = value
        plan = _plan(world.gitlab, tmp_path, ALPHA)
        assert plan.errors == [f"pipeline {world.alpha_pipeline} of tag 1.5.0 of hive/alpha has 0 jobs named 'build_wheel' built from the tag"], field
        assert world.gitlab.downloads == []


def test_a_pipeline_that_shows_no_jobs_points_to_the_settings(tmp_path: Path) -> None:
    world = _world()
    world.gitlab.pipeline_jobs[world.alpha_pipeline] = []
    assert "shows no jobs: this job's token cannot read them (see 'Required settings'" in _plan(world.gitlab, tmp_path, ALPHA).errors[0]


def test_a_failed_job_is_not_a_source(tmp_path: Path) -> None:
    gitlab = FakeGitLab()
    gitlab.add_tag(ALPHA.project, RELEASE, _commit("alpha"))
    pipeline = gitlab.add_pipeline(ALPHA.project, RELEASE, _commit("alpha"), ALPHA_JOBS, status="failed")
    number = gitlab.job(pipeline, "build_wheel")["id"]
    assert _plan(gitlab, tmp_path, ALPHA).errors == [f"job 'build_wheel' (#{number}) of pipeline {pipeline} of tag 1.5.0 of hive/alpha is failed, not success"]
    assert gitlab.downloads == []


def test_of_several_pipelines_of_the_tag_the_newest_at_the_tags_commit_is_used(tmp_path: Path) -> None:
    gitlab = FakeGitLab()
    gitlab.add_tag(ALPHA.project, RELEASE, _commit("alpha"))
    gitlab.add_pipeline(ALPHA.project, RELEASE, _commit("alpha"), {"build_wheel": {f"dist/{ALPHA_WHEEL}": b"first build"}})
    rebuilt = gitlab.add_pipeline(ALPHA.project, RELEASE, _commit("alpha"), {"build_wheel": {f"dist/{ALPHA_WHEEL}": b"second build"}})
    # newer still, but not the tag's: the tag pointed elsewhere then, and a branch carries the tag's name
    gitlab.add_pipeline(ALPHA.project, RELEASE, _commit("where the tag was before"), {"build_wheel": {f"dist/{ALPHA_WHEEL}": b"moved"}})
    gitlab.add_pipeline(ALPHA.project, RELEASE, _commit("alpha"), {"build_wheel": {f"dist/{ALPHA_WHEEL}": b"branch"}}, for_tag=False)
    plan = _plan(gitlab, tmp_path, ALPHA)
    assert plan.errors == [] and plan.pipeline["id"] == rebuilt and plan.files[0].sha256 == _sha(b"second build")


def test_the_newest_tag_pipeline_is_the_release_even_when_its_job_failed(tmp_path: Path) -> None:
    gitlab = FakeGitLab()
    gitlab.add_tag(ALPHA.project, RELEASE, _commit("alpha"))
    gitlab.add_pipeline(ALPHA.project, RELEASE, _commit("alpha"), ALPHA_JOBS)
    newest = gitlab.add_pipeline(ALPHA.project, RELEASE, _commit("alpha"), ALPHA_JOBS, status="canceled")
    plan = _plan(gitlab, tmp_path, ALPHA)
    assert len(plan.errors) == 1 and f"of pipeline {newest} of tag 1.5.0 of hive/alpha is canceled, not success" in plan.errors[0]
    assert gitlab.downloads == [], "no silent fallback to an older build"


def test_a_tag_whose_only_pipelines_are_of_another_commit_or_a_branch_has_no_pipeline(tmp_path: Path) -> None:
    gitlab = FakeGitLab()
    gitlab.add_tag(ALPHA.project, RELEASE, _commit("alpha"))
    gitlab.add_pipeline(ALPHA.project, RELEASE, _commit("where the tag was before"), ALPHA_JOBS)
    gitlab.add_pipeline(ALPHA.project, RELEASE, _commit("alpha"), ALPHA_JOBS, for_tag=False)
    plan = _plan(gitlab, tmp_path, ALPHA)
    assert len(plan.errors) == 1 and f"hive/alpha has no pipeline of tag 1.5.0 at the tag's commit {_commit('alpha')[:8]}" in plan.errors[0]


def test_expired_artifacts_are_a_clear_error(tmp_path: Path) -> None:
    gitlab = FakeGitLab()
    gitlab.add_tag(BETA.project, "2.0.0", _commit("beta"))
    gitlab.add_tag(BETA.project, ALIAS, _commit("beta"))
    pipeline = gitlab.add_pipeline(BETA.project, "2.0.0", _commit("beta"), BETA_JOBS, expired=True)
    number = gitlab.job(pipeline, "build_wheel: [3.12]")["id"]
    assert _plan(gitlab, tmp_path).errors == [
        f"the artifacts of job 'build_wheel: [3.12]' (#{number}) of tag 2.0.0 of hive/beta have expired (expiry 2026-01-08T00:00:00Z): "
        "start a new pipeline on tag 2.0.0 in hive/beta to build them again, then run this job again"]


def _world_with_alpha_expired() -> World:
    """alpha's tag pipeline lost its artifacts; beta is as in _world()."""
    world = _world(alpha=False)
    world.gitlab.add_tag(ALPHA.project, RELEASE, _commit("alpha"))
    world.gitlab.add_pipeline(ALPHA.project, RELEASE, _commit("alpha"), ALPHA_JOBS, expired=True)
    return world


def test_a_package_already_on_pypi_needs_no_artifacts(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    world, content = _world_with_alpha_expired(), {("hiveio-alpha", RELEASE): {ALPHA_WHEEL: _sha(b"an earlier build")}}
    code, uploader = _run(world.gitlab, tmp_path, PUBLISHING, content)
    output = capsys.readouterr().out
    assert code == 0 and [name for name, _ in uploader.uploaded] == list(BETA_WHEELS), "alpha is left alone, beta is published"
    assert "hiveio-alpha (built by hive/alpha): ok" in output
    assert f"note      the artifacts of the tag's jobs have expired and pypi.org already has version {RELEASE}: nothing to publish." in output
    assert "These files were not compared with the tag's build:" in output and f"{ALPHA_WHEEL}  sha256 {_sha(b'an earlier build')}" in output


def test_expired_artifacts_of_a_version_pypi_lacks_still_stop_the_run(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # PyPI has another version of alpha, not this one
    content = {("hiveio-alpha", "1.4.0"): {"hiveio_alpha-1.4.0-py3-none-any.whl": _sha(b"old")}}
    code, uploader = _run(_world_with_alpha_expired().gitlab, tmp_path, PUBLISHING, content)
    output = capsys.readouterr().out
    assert code == 1 and uploader.uploaded == [] and "have expired" in output and "nothing to publish" not in output


def test_a_published_version_is_still_compared_while_its_artifacts_exist(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    content = {("hiveio-alpha", RELEASE): {ALPHA_WHEEL: _sha(b"an earlier build")}}
    code, uploader = _run(_world().gitlab, tmp_path, PUBLISHING, content)
    assert code == 1 and uploader.uploaded == [] and "with another sha256" in capsys.readouterr().out


def test_the_version_asked_of_pypi_is_the_version_tag_without_its_v(tmp_path: Path) -> None:
    gitlab = FakeGitLab()
    gitlab.add_tag(ALPHA.project, "v1.5.0.1", _commit("alpha"))
    gitlab.add_tag(ALPHA.project, ALIAS, _commit("alpha"))
    gitlab.add_pipeline(ALPHA.project, "v1.5.0.1", _commit("alpha"), ALPHA_JOBS, expired=True)
    plan = _plan(gitlab, tmp_path, ALPHA, index_content={("hiveio-alpha", "1.5.0.1"): {"hiveio_alpha-1.5.0.1-py3-none-any.whl": "a" * 64}})
    assert plan.errors == [] and plan.files == [] and "already has version 1.5.0.1" in plan.notes[0]


def test_a_pypi_that_cannot_be_read_does_not_turn_expired_artifacts_into_nothing_to_publish(tmp_path: Path) -> None:
    gitlab = _world_with_alpha_expired().gitlab
    services = publish.Services(gitlab, FakeIndex({}, failing_reads=1), FakeUploader({}))
    plan = publish.plan_package(services, ALPHA, RELEASE, tmp_path)
    assert plan.errors == ["cannot read hiveio-alpha 1.5.0 from pypi.org: HTTP 503"] and plan.notes == []


def test_artifacts_gone_at_download_time_are_reported_as_expired(tmp_path: Path) -> None:
    world = _world()
    del world.gitlab.job_artifacts[world.gitlab.job(world.alpha_pipeline, "build_wheel")["id"]]
    assert "have expired" in _plan(world.gitlab, tmp_path, ALPHA).errors[0]


def test_artifacts_that_are_not_an_archive_are_an_error(tmp_path: Path) -> None:
    world = _world()
    world.gitlab.job_artifacts[world.gitlab.job(world.alpha_pipeline, "build_wheel")["id"]] = b"<html>sign in</html>"
    assert "are not a zip archive" in _plan(world.gitlab, tmp_path, ALPHA).errors[0]


# ---- PyPI: same hash = skip, other hash = error, absent = upload -----------------------------------

def test_a_file_pypi_lacks_is_to_upload(tmp_path: Path) -> None:
    plan = _plan(_world().gitlab, tmp_path, ALPHA)
    assert plan.errors == [] and [item.result for item in plan.files] == [publish.TO_UPLOAD]


def test_a_file_already_on_pypi_with_the_same_hash_is_skipped(tmp_path: Path) -> None:
    plan = _plan(_world().gitlab, tmp_path, ALPHA, index_content={("hiveio-alpha", "1.5.0"): {ALPHA_WHEEL: _sha(b"alpha")}})
    assert plan.errors == [] and [item.result for item in plan.files] == [publish.ALREADY_PUBLISHED]


def test_a_file_already_on_pypi_with_another_hash_is_an_error(tmp_path: Path) -> None:
    plan = _plan(_world().gitlab, tmp_path, ALPHA, index_content={("hiveio-alpha", "1.5.0"): {ALPHA_WHEEL: _sha(b"published by hand")}})
    assert plan.errors == [f"pypi.org already has {ALPHA_WHEEL} with another sha256 ({_sha(b'published by hand')}, built file: {_sha(b'alpha')})"]
    assert plan.files[0].result not in (publish.TO_UPLOAD, publish.ALREADY_PUBLISHED)


def test_other_files_of_the_version_on_pypi_do_not_matter(tmp_path: Path) -> None:
    plan = _plan(_world().gitlab, tmp_path, ALPHA, index_content={("hiveio-alpha", "1.5.0"): {"hiveio_alpha-1.5.0.tar.gz": _sha(b"sdist")}})
    assert plan.errors == [] and [item.result for item in plan.files] == [publish.TO_UPLOAD]


# ---- a trial run (no token) ------------------------------------------------------------------------

def test_a_trial_run_prints_the_plan_and_uploads_nothing(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    world = _world()
    content = {("hiveio-beta-lib", "2.0.0"): {BETA_WHEELS[0]: _sha(b"beta312")}}
    code, uploader = _run(world.gitlab, tmp_path, index_content=content)
    output = capsys.readouterr().out
    assert code == 0 and uploader.uploaded == []
    assert content == {("hiveio-beta-lib", "2.0.0"): {BETA_WHEELS[0]: _sha(b"beta312")}}
    assert "Release 1.5.0: trial run, nothing will be uploaded." in output and "==== Plan: release 1.5.0 ====" in output
    # package, the tag found for the release (and the version tag an alias points to), pipeline, jobs, files, sha256, state
    assert "hiveio-alpha (built by hive/alpha): ok" in output
    assert f"tag       1.5.0 (commit {_commit('alpha')[:8]})" in output
    assert f"tag       ccc-alias-1.5.0 -> version tag 2.0.0 (commit {_commit('beta')[:8]})" in output
    assert f"pipeline  {world.beta_pipeline} (success) https://gitlab.example/hive/beta/-/pipelines/{world.beta_pipeline}" in output
    assert "job       build_wheel: [3.14]" in output and "artifacts expire 2026-01-08T00:00:00Z" in output
    assert f"file      {ALPHA_WHEEL}\n              sha256 {_sha(b'alpha')}\n              not on pypi.org: to upload" in output
    assert f"file      {BETA_WHEELS[0]}\n              sha256 {_sha(b'beta312')}\n              already on pypi.org with the same sha256" in output
    assert f"file      {BETA_WHEELS[1]}\n              sha256 {_sha(b'beta314')}\n              not on pypi.org: to upload" in output
    # ... and how to publish
    assert "This was a trial run: nothing was uploaded. To publish the 2 file(s)" in output
    assert "PUBLISH_PYPI_TOKEN" in output and "Retry job with modified values" in output and "Revoke the token" in output
    assert "REVOKE THE TOKEN NOW" not in output, "no token was given"


def test_a_trial_run_with_everything_published_says_so(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    content = {("hiveio-alpha", "1.5.0"): {ALPHA_WHEEL: _sha(b"alpha")}}
    assert _run(_world(beta=False).gitlab, tmp_path, index_content=content, packages=[ALPHA])[0] == 0
    output = capsys.readouterr().out
    assert "there is nothing left to publish" in output and "To publish" not in output


def test_an_empty_token_is_a_trial_run(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, uploader = _run(_world().gitlab, tmp_path, {**PUBLISHING, "PUBLISH_PYPI_TOKEN": "  "})
    assert code == 0 and uploader.uploaded == [] and "trial run" in capsys.readouterr().out


def test_a_trial_run_with_a_failing_package_exits_1_and_reports_every_package(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    gitlab = _world(beta=False).gitlab
    gitlab.add_tag(BETA.project, "2.0.0", _commit("beta"))
    code, uploader = _run(gitlab, tmp_path)
    output = capsys.readouterr().out
    assert code == 1 and uploader.uploaded == []
    assert "hiveio-alpha (built by hive/alpha): ok" in output and "hiveio-beta.lib (built by hive/beta): FAILED" in output
    assert "ERROR: hive/beta has neither tag 1.5.0 nor tag ccc-alias-1.5.0" in output
    assert "CHECKS FAILED: nothing was uploaded." in output and "To publish" not in output


def test_without_a_release_tag_there_is_no_run(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, uploader = _run(_world().gitlab, tmp_path, {"CI_COMMIT_BRANCH": "develop"})
    assert code == 1 and uploader.uploaded == [] and "CI_COMMIT_TAG is not set" in capsys.readouterr().out


# ---- publishing (with a fake uploader) -------------------------------------------------------------

def test_with_a_token_the_files_are_uploaded_in_configuration_order_and_verified(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    content: Dict[Tuple[str, str], Dict[str, str]] = {}
    code, uploader = _run(_world().gitlab, tmp_path, PUBLISHING, content)
    output = capsys.readouterr().out
    assert code == 0
    assert uploader.uploaded == [(ALPHA_WHEEL, FAKE_TOKEN), (BETA_WHEELS[0], FAKE_TOKEN), (BETA_WHEELS[1], FAKE_TOKEN)]
    assert content[("hiveio-beta-lib", "2.0.0")] == {BETA_WHEELS[0]: _sha(b"beta312"), BETA_WHEELS[1]: _sha(b"beta314")}
    assert "Release 1.5.0: publishing to pypi.org." in output and "==== Summary: release 1.5.0 ====" in output
    assert output.count("uploaded and verified") == 3
    assert "https://pypi.org/project/hiveio-alpha/1.5.0/" in output and "https://pypi.org/project/hiveio-beta.lib/2.0.0/" in output
    assert output.rstrip().splitlines()[-1].startswith("REVOKE THE TOKEN NOW")


def test_the_token_never_reaches_the_output(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # the fake uploader echoes the token it was given, as a careless tool would
    code, uploader = _run(_world().gitlab, tmp_path, PUBLISHING)
    captured = capsys.readouterr()
    assert code == 0 and uploader.uploaded
    assert FAKE_TOKEN not in captured.out + captured.err and "[REDACTED]" in captured.out


def test_files_already_on_pypi_are_skipped_and_a_partial_publication_is_completed(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    content = {("hiveio-alpha", "1.5.0"): {ALPHA_WHEEL: _sha(b"alpha")}, ("hiveio-beta-lib", "2.0.0"): {BETA_WHEELS[0]: _sha(b"beta312")}}
    code, uploader = _run(_world().gitlab, tmp_path, PUBLISHING, content)
    output = capsys.readouterr().out
    assert code == 0 and [name for name, _ in uploader.uploaded] == [BETA_WHEELS[1]]
    assert output.count("already on pypi.org with the same sha256: nothing to upload") == 2 and output.count("uploaded and verified") == 1


def test_every_check_of_every_package_runs_before_the_first_upload(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # the first package is fine, the last one is not: nothing at all is uploaded
    world = _world()
    world.gitlab.job(world.beta_pipeline, "build_wheel: [3.14]")["status"] = "failed"
    content: Dict[Tuple[str, str], Dict[str, str]] = {}
    code, uploader = _run(world.gitlab, tmp_path, PUBLISHING, content)
    output = capsys.readouterr().out
    assert code == 1 and uploader.uploaded == [] and not content
    assert "hiveio-alpha (built by hive/alpha): ok" in output and "not on pypi.org: not uploaded, the checks failed" in output
    assert "CHECKS FAILED: nothing was uploaded." in output
    assert "REVOKE THE TOKEN NOW" in output, "the token was given to the job, whatever the job did with it"


def test_a_conflicting_file_on_pypi_stops_everything_before_the_first_upload(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    content = {("hiveio-beta-lib", "2.0.0"): {BETA_WHEELS[1]: _sha(b"published by hand")}}
    code, uploader = _run(_world().gitlab, tmp_path, PUBLISHING, content)
    assert code == 1 and uploader.uploaded == []
    assert f"pypi.org already has {BETA_WHEELS[1]} with another sha256" in capsys.readouterr().out


def test_an_upload_failure_stops_at_once_and_leaves_later_files_alone(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    content: Dict[Tuple[str, str], Dict[str, str]] = {}
    code, uploader = _run(_world().gitlab, tmp_path, PUBLISHING, content, FakeUploader(content, fail_on=BETA_WHEELS[0]))
    output = capsys.readouterr().out
    assert code == 1 and [name for name, _ in uploader.uploaded] == [ALPHA_WHEEL, BETA_WHEELS[0]]
    assert "UPLOAD FAILED" in output and "not attempted" in output and "PUBLICATION STOPPED at the first failed file" in output
    assert "running the job again completes the publication" in output and "REVOKE THE TOKEN NOW" in output
    assert "https://pypi.org/project/hiveio-alpha/1.5.0/" in output and "https://pypi.org/project/hiveio-beta.lib" not in output


def test_the_hash_read_back_from_pypi_must_match(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    content: Dict[Tuple[str, str], Dict[str, str]] = {}
    code, uploader = _run(_world().gitlab, tmp_path, PUBLISHING, content, FakeUploader(content, corrupt=ALPHA_WHEEL))
    output = capsys.readouterr().out
    assert code == 1 and [name for name, _ in uploader.uploaded] == [ALPHA_WHEEL], "nothing is uploaded after a mismatch"
    assert f"SHA256 MISMATCH on pypi.org: {_sha(b'something else')}" in output and "PUBLICATION STOPPED" in output


def _upload(tmp_path: Path, index: FakeIndex, naps: List[float]) -> Tuple[bool, Any]:
    plan = _plan(_world().gitlab, tmp_path, ALPHA)
    services = publish.Services(FakeGitLab(), index, FakeUploader(index.content))
    return publish.upload_all([plan], services, FAKE_TOKEN, sleep=naps.append), plan


def test_the_read_back_is_retried_until_pypi_lists_the_file(tmp_path: Path) -> None:
    naps: List[float] = []
    succeeded, plan = _upload(tmp_path, FakeIndex({}, visible_after=3), naps)
    assert succeeded and plan.files[0].result == "uploaded and verified" and len(naps) == 3


def test_a_file_pypi_never_lists_is_a_failure(tmp_path: Path) -> None:
    naps: List[float] = []
    succeeded, plan = _upload(tmp_path, FakeIndex({}, visible_after=10 ** 6), naps)
    assert not succeeded and "does not list it yet" in plan.files[0].result and len(naps) == 23


def test_the_read_back_is_retried_through_errors_of_pypi(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    naps: List[float] = []
    succeeded, plan = _upload(tmp_path, FakeIndex({}, failing_reads=2), naps)
    assert succeeded and plan.files[0].result == "uploaded and verified" and len(naps) == 2
    assert capsys.readouterr().out.count("HTTP 503; trying again") == 2


def test_a_read_back_that_keeps_failing_ends_with_a_summary_not_a_crash(tmp_path: Path) -> None:
    naps: List[float] = []
    succeeded, plan = _upload(tmp_path, FakeIndex({}, failing_reads=10 ** 6), naps)
    assert not succeeded and "does not list it yet: check by hand" in plan.files[0].result


def test_the_reminder_to_revoke_comes_even_after_a_crash(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    class Broken(FakeGitLab):
        def tag(self, project: str, name: str) -> Optional[Dict[str, Any]]:
            raise RuntimeError("not foreseen")

    with pytest.raises(RuntimeError, match="not foreseen"):
        _run(Broken(), tmp_path, PUBLISHING)
    assert capsys.readouterr().out.rstrip().splitlines()[-1].startswith("REVOKE THE TOKEN NOW")


def test_an_error_that_quotes_the_token_is_printed_without_it(tmp_path: Path, capsys: pytest.CaptureFixture[str],
                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    # the token given is too short to be recognised by its shape; the other one is not the token given
    def fail(path: Path) -> None:
        raise publish.PublishError(f"{path}: found pypi-hunter2 and {FAKE_TOKEN}")

    monkeypatch.setattr(publish, "load_packages", fail)
    assert _run(_world().gitlab, tmp_path, {**PUBLISHING, "PUBLISH_PYPI_TOKEN": "pypi-hunter2"})[0] == 1
    output = capsys.readouterr().out
    assert "ERROR:" in output and "found [REDACTED] and [REDACTED]" in output and FAKE_TOKEN not in output and "hunter2" not in output


@pytest.mark.parametrize("environment, message", [
    ({"PUBLISH_PYPI_TOKEN": "hunter2"}, "PUBLISH_PYPI_TOKEN is not a PyPI API token"),
    ({"CI_COMMIT_REF_PROTECTED": "false"}, "publishing runs only on a protected tag of this repository"),
    ({"CI_COMMIT_TAG": ""}, "CI_COMMIT_TAG is not set"),
])
def test_publishing_needs_a_pypi_token_and_a_protected_tag(tmp_path: Path, capsys: pytest.CaptureFixture[str],
                                                           environment: Dict[str, str], message: str) -> None:
    code, uploader = _run(_world().gitlab, tmp_path, {**PUBLISHING, **environment})
    output = capsys.readouterr().out
    assert code == 1 and uploader.uploaded == [] and message in output
    assert "hunter2" not in output and "REVOKE THE TOKEN NOW" in output


def _world_with_this_tag(commit: str = BY_HAND["CI_COMMIT_SHA"], protected: bool = True) -> FakeGitLab:
    gitlab = _world().gitlab
    gitlab.add_tag(THIS, RELEASE, commit, protected)
    return gitlab


def test_outside_a_job_it_publishes_from_the_commit_of_the_protected_tag_of_this_repository(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, uploader = _run(_world_with_this_tag(), tmp_path, BY_HAND)
    output = capsys.readouterr().out
    assert code == 0 and [name for name, _ in uploader.uploaded] == [ALPHA_WHEEL, *BETA_WHEELS]
    last = output.rstrip().splitlines()[-1]
    assert last.startswith("REVOKE THE TOKEN NOW") and "GitLab keeps the value" not in last, "no job holds the token"


@pytest.mark.parametrize("gitlab, environment, message", [
    (_world().gitlab, {}, f"{THIS} has no protected tag {RELEASE}"),
    (_world_with_this_tag(protected=False), {}, f"{THIS} has no protected tag {RELEASE}"),
    (_world_with_this_tag(), {"CI_COMMIT_SHA": "f" * 40}, "this checkout is at ffffffff"),
    (_world_with_this_tag(), {"CI_COMMIT_SHA": ""}, "this checkout is at an unknown commit"),
    (_world_with_this_tag(), {"CI_PROJECT_PATH": ""}, "CI_PROJECT_PATH is not set"),
    # what GitLab says in a job counts only in a job
    (_world().gitlab, {"CI_COMMIT_REF_PROTECTED": "true"}, f"{THIS} has no protected tag {RELEASE}"),
])
def test_outside_a_job_publishing_needs_the_protected_tag_and_its_commit_checked_out(
        tmp_path: Path, capsys: pytest.CaptureFixture[str], gitlab: FakeGitLab, environment: Dict[str, str], message: str) -> None:
    code, uploader = _run(gitlab, tmp_path, {**BY_HAND, **environment})
    output = capsys.readouterr().out
    assert code == 1 and uploader.uploaded == [] and message in output and "REVOKE THE TOKEN NOW" in output


def test_a_trial_run_outside_a_job_needs_no_tag_here_and_says_how_to_publish_by_hand(
        tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    code, uploader = _run(_world().gitlab, tmp_path, BY_HAND_TRIAL)
    output = capsys.readouterr().out
    assert code == 0 and uploader.uploaded == []
    assert "Run the same command again with the environment variable PUBLISH_PYPI_TOKEN" in output
    assert "Retry job with modified values" not in output


@pytest.mark.parametrize("environment", [
    {**TRIAL, "CI_PROJECT_PATH": THIS},
    {**PUBLISHING, "CI_PROJECT_PATH": THIS},
    BY_HAND,
], ids=["trial in the job", "publishing in the job", "publishing by hand"])
def test_a_release_tag_outside_the_default_branch_stops_the_run_before_any_check(
        tmp_path: Path, capsys: pytest.CaptureFixture[str], environment: Dict[str, str]) -> None:
    gitlab = _world_with_this_tag()
    gitlab.branches[BY_HAND["CI_COMMIT_SHA"]] = ["main", "someone/work"]
    code, uploader = _run(gitlab, tmp_path, environment)
    output = capsys.readouterr().out
    assert code == 1 and uploader.uploaded == [] and gitlab.downloads == []
    assert f"tag {RELEASE} of this repository names commit {BY_HAND['CI_COMMIT_SHA'][:8]}, which is not in the default branch develop" in output


def test_a_release_tag_on_the_default_branch_passes_in_the_job(tmp_path: Path) -> None:
    code, uploader = _run(_world_with_this_tag(), tmp_path, {**PUBLISHING, "CI_PROJECT_PATH": THIS})
    assert code == 0 and len(uploader.uploaded) == 3


def test_what_everyone_may_read_of_this_repository_is_asked_again_without_a_refused_job_token() -> None:
    api = "https://gitlab.example/api/v4"
    project, refs = f"{api}/projects/hive%2Fthis", f"{api}/projects/hive%2Fthis/repository/commits/abc/refs?type=branch&per_page=100&page=1"

    class JobTokenRefused(FakeHttp):
        def get(self, url: str, headers: Optional[Dict[str, str]] = None, limit: int = 0) -> Any:
            if headers and url in (project, refs):
                self.requests.append((url, dict(headers)))
                return publish.Response(403, b'{"message": "403 Forbidden"}')
            return super().get(url, headers, limit)

    http = JobTokenRefused({project: (200, b'{"default_branch": "develop"}'), refs: (200, b'[{"type": "branch", "name": "develop"}]'),
                            f"{api}/projects/hive%2Fthis/jobs/9/artifacts": (403, b'{"message": "403 Forbidden"}')})
    gitlab = publish.GitLab(http, api, {"JOB-TOKEN": "job-token"})
    assert gitlab.default_branch("hive/this") == "develop" and gitlab.branches_with("hive/this", "abc") == ["develop"]
    assert [headers for url, headers in http.requests if url == project] == [{"JOB-TOKEN": "job-token"}, {}]
    # everything else keeps failing with the token: artifacts are not public
    with pytest.raises(publish.PublishError, match="HTTP 403"):
        gitlab.artifacts("hive/this", 9)
    assert [headers for url, headers in http.requests if url.endswith("/artifacts")] == [{"JOB-TOKEN": "job-token"}]


def test_uv_gets_the_token_through_its_environment_never_on_the_command_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: Dict[str, Any] = {}

    class Done:
        returncode = 0
        stdout = f"Uploading with {FAKE_TOKEN}\n"

    def fake_run(command: List[str], **options: Any) -> Done:
        seen.update(command=command, environment=options["env"])
        return Done()

    monkeypatch.setattr(publish.subprocess, "run", fake_run)
    wheel = tmp_path / ALPHA_WHEEL
    wheel.write_bytes(b"alpha")
    succeeded, output = publish.uv_publish(wheel, FAKE_TOKEN)
    assert succeeded and FAKE_TOKEN not in output and "[REDACTED]" in output
    assert seen["command"][:2] == ["uv", "publish"] and seen["command"][-1] == str(wheel)
    assert "https://upload.pypi.org/legacy/" in seen["command"]
    assert not any(FAKE_TOKEN in argument for argument in seen["command"])
    assert seen["environment"]["UV_PUBLISH_TOKEN"] == FAKE_TOKEN


def test_a_missing_uv_is_a_failed_upload_not_a_crash(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def no_uv(command: List[str], **options: Any) -> None:
        del options
        raise FileNotFoundError(2, "No such file or directory", command[0])

    monkeypatch.setattr(publish.subprocess, "run", no_uv)
    succeeded, output = publish.uv_publish(tmp_path / ALPHA_WHEEL, FAKE_TOKEN)
    assert not succeeded and output.startswith("cannot run uv:") and FAKE_TOKEN not in output


def test_main_takes_the_token_out_of_the_process_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen: Dict[str, Any] = {}

    def fake_run(environment: Dict[str, str], services: Any, packages_file: Path, work: Path) -> int:
        del services, work
        seen.update(token=environment.get("PUBLISH_PYPI_TOKEN"), inherited=publish.os.environ.get("PUBLISH_PYPI_TOKEN"), packages=packages_file)
        return 0

    monkeypatch.setenv("PUBLISH_PYPI_TOKEN", FAKE_TOKEN)
    monkeypatch.setenv("CI_JOB_TOKEN", "job-token")
    monkeypatch.setenv("CI_API_V4_URL", "https://gitlab.example/api/v4")
    monkeypatch.setattr(publish, "run", fake_run)
    monkeypatch.chdir(tmp_path)
    assert publish.main() == 0
    assert seen == {"token": FAKE_TOKEN, "inherited": None, "packages": ROOT / "pypi-publish" / "packages.json"}


def test_main_needs_to_be_told_where_gitlab_is(monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.delenv("CI_API_V4_URL", raising=False)
    monkeypatch.setattr(publish, "run", lambda *arguments: pytest.fail("must not run"))
    assert publish.main() == 1 and "CI_API_V4_URL is not set" in capsys.readouterr().out


def test_redact_removes_the_token_and_anything_token_shaped() -> None:
    assert publish.redact(f"user hunter2 sent {FAKE_TOKEN}", "hunter2") == "user [REDACTED] sent [REDACTED]"
    assert publish.redact("the pypi-token setting of poetry") == "the pypi-token setting of poetry"


# ---- the static package list -----------------------------------------------------------------------

def test_the_repository_package_list_loads_in_publication_order() -> None:
    packages = publish.load_packages(ROOT / "pypi-publish" / "packages.json")
    assert [(package.name, package.project) for package in packages] == [
        ("hiveio-api-client-runtime", "hive/wax-spec-generator"), ("hiveio-api", "hive/hive"), ("hiveio-beekeepy", "hive/beekeeper"),
        ("hiveio-wax", "hive/wax"), ("hiveio-test-tools", "hive/wax"), ("hiveio-clive", "hive/clive")]
    assert packages[3].jobs == ("build_wheel: [3.12]", "build_wheel: [3.14]") and packages[3].artifact_path == "python/wax/dist"
    raw = json.loads((ROOT / "pypi-publish" / "packages.json").read_text())["packages"]
    assert all(set(entry) == {"name", "project", "jobs", "artifactPath"} for entry in raw)


def test_the_script_names_no_project_and_no_package() -> None:
    source = SCRIPT.read_text()
    for package in publish.load_packages(ROOT / "pypi-publish" / "packages.json"):
        assert package.name not in source and package.project not in source and package.name.replace("-", "_") not in source
        assert package.project.split("/")[0] + "/" not in source
    assert "common-ci-configuration" not in source and "https://gitlab" not in source, "nor this repository, nor a GitLab host"


@pytest.mark.parametrize("entry, message", [
    ({"name": "a", "project": "g/a", "artifactPath": "dist"}, "needs name, project, jobs"),
    ({"name": "a", "project": "g/a", "jobs": [], "artifactPath": "dist"}, "at least one job name"),
    ({"name": "a", "project": "", "jobs": ["j"], "artifactPath": "dist"}, "needs a name, a project"),
    ({"name": "a", "project": "g/a", "jobs": ["j"], "artifactPath": "dist", "tag": "1.0"}, "unknown key"),
    ({"name": "a", "project": "g/a", "jobs": ["j"], "artifactPath": "dist", "source": "registry"}, "unknown key"),
])
def test_a_faulty_package_list_is_rejected(tmp_path: Path, entry: Dict[str, Any], message: str) -> None:
    path = tmp_path / "packages.json"
    path.write_text(json.dumps({"packages": [entry]}))
    with pytest.raises(publish.PublishError, match=message):
        publish.load_packages(path)


def test_a_package_listed_twice_or_an_empty_list_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "packages.json"
    entry = {"name": "hiveio-a", "project": "g/a", "jobs": ["j"], "artifactPath": "dist"}
    path.write_text(json.dumps({"packages": [entry, {**entry, "name": "Hiveio_A"}]}))
    with pytest.raises(publish.PublishError, match="hiveio-a is listed twice"):
        publish.load_packages(path)
    path.write_text(json.dumps({"packages": []}))
    with pytest.raises(publish.PublishError, match="the package list is empty"):
        publish.load_packages(path)


def test_an_unreadable_package_list_fails_the_run_with_the_reminder(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    services = publish.Services(FakeGitLab(), FakeIndex(), FakeUploader({}))
    assert publish.run(PUBLISHING, services, tmp_path / "missing.json", tmp_path) == 1
    output = capsys.readouterr().out
    assert "cannot read the package list" in output and "REVOKE THE TOKEN NOW" in output and FAKE_TOKEN not in output


# ---- the GitLab layer, PyPI's JSON API and the job definition --------------------------------------

class FakeHttp:
    """publish.Http stand-in answering from a table of URL -> (status, body)."""

    def __init__(self, answers: Dict[str, Tuple[int, bytes]]) -> None:
        self.answers = answers
        self.requests: List[Tuple[str, Dict[str, str]]] = []

    def get(self, url: str, headers: Optional[Dict[str, str]] = None, limit: int = 0) -> Any:
        del limit
        self.requests.append((url, dict(headers or {})))
        status, body = self.answers.get(url, (404, b"{}"))
        return publish.Response(status, body)


def test_gitlab_layer_builds_the_documented_requests_and_sends_the_job_token() -> None:
    api = "https://gitlab.example/api/v4"
    http = FakeHttp({
        f"{api}/projects/hive%2Fwax/repository/tags/ccc-alias-1.28.10": (200, b'{"name": "ccc-alias-1.28.10", "protected": true}'),
        f"{api}/projects/hive%2Fwax/repository/tags?per_page=100&page=1": (200, json.dumps([{"name": f"t{number}"} for number in range(100)]).encode()),
        f"{api}/projects/hive%2Fwax/repository/tags?per_page=100&page=2": (200, b'[{"name": "last"}]'),
        f"{api}/projects/hive%2Fwax/pipelines?ref=1.28.10-rc0&per_page=100&page=1": (200, b'[{"id": 1}, {"id": 5}]'),
        f"{api}/projects/hive%2Fwax/pipelines/5": (200, b'{"id": 5, "tag": true}'),
        f"{api}/projects/hive%2Fwax/pipelines/5/jobs?per_page=100&page=1": (200, b'[{"id": 9, "name": "build_wheel: [3.12]"}]'),
        f"{api}/projects/hive%2Fwax/jobs/9/artifacts": (200, b"zip"),
    })
    gitlab = publish.GitLab(http, api + "/", {"JOB-TOKEN": "job-token"})
    assert gitlab.tag("hive/wax", "ccc-alias-1.28.10")["protected"] is True
    assert gitlab.tag("hive/wax", "0.0.1") is None
    assert len(gitlab.tags("hive/wax")) == 101
    assert [pipeline["id"] for pipeline in gitlab.pipelines("hive/wax", "1.28.10-rc0")] == [5, 1]
    assert gitlab.pipeline("hive/wax", 5) == {"id": 5, "tag": True} and gitlab.pipeline("hive/wax", 6) is None
    assert gitlab.jobs("hive/wax", 5)[0]["id"] == 9
    assert gitlab.artifacts("hive/wax", 9) == b"zip" and gitlab.artifacts("hive/wax", 10) is None
    assert all(headers == {"JOB-TOKEN": "job-token"} for _, headers in http.requests)


def test_a_refused_gitlab_call_names_the_missing_permission_and_the_docs() -> None:
    api = "https://gitlab.example/api/v4"
    body = b'{"message": "403 Forbidden - The following token permission is required: read_jobs."}'
    gitlab = publish.GitLab(FakeHttp({f"{api}/projects/hive%2Fwax/jobs/9/artifacts": (403, body)}), api, {})
    with pytest.raises(publish.PublishError, match=r"HTTP 403 .*read_jobs.*'Required settings' in docs/pypi-publishing\.md"):
        gitlab.artifacts("hive/wax", 9)
    assert "## Required settings" in (ROOT / "docs" / "pypi-publishing.md").read_text()


def test_a_project_the_token_cannot_see_is_not_reported_as_a_missing_tag() -> None:
    api = "https://gitlab.example/api/v4"
    http = FakeHttp({
        f"{api}/projects/hive%2Fhidden/repository/tags/1.5.0": (404, b'{"message": "404 Project Not Found"}'),
        f"{api}/projects/hive%2Falpha/repository/tags/1.5.0": (404, b'{"message": "404 Tag Not Found"}'),
    })
    gitlab = publish.GitLab(http, api, {})
    assert gitlab.tag("hive/alpha", "1.5.0") is None
    with pytest.raises(publish.PublishError, match=r"cannot read tag 1\.5\.0 of hive/hidden: HTTP 404 404 Project Not Found.*'Required settings'"):
        gitlab.tag("hive/hidden", "1.5.0")


def test_an_answer_that_is_not_json_is_an_error_not_a_crash() -> None:
    api = "https://gitlab.example/api/v4"
    http = FakeHttp({
        f"{api}/projects/hive%2Falpha/repository/tags/1.5.0": (200, b"<html>sign in</html>"),
        "https://pypi.org/pypi/hiveio-alpha/1.5.0/json": (200, b"<html>maintenance</html>"),
    })
    with pytest.raises(publish.PublishError, match="cannot read tag 1.5.0 of hive/alpha: the answer is not JSON"):
        publish.GitLab(http, api, {}).tag("hive/alpha", "1.5.0")
    with pytest.raises(publish.PublishError, match="cannot read hiveio-alpha 1.5.0 from pypi.org: the answer is not JSON"):
        publish.Index(http).files("hiveio-alpha", "1.5.0")


def test_a_list_that_does_not_end_is_an_error_not_a_silent_cut() -> None:
    class Endless:
        def get(self, url: str, headers: Optional[Dict[str, str]] = None, limit: int = 0) -> Any:
            del url, headers, limit
            return publish.Response(200, json.dumps([{"name": "t"}] * 100).encode())

    with pytest.raises(publish.PublishError, match="cannot read the tags of hive/alpha: more than 5000 entries"):
        publish.GitLab(Endless(), "https://gitlab.example/api/v4", {}).tags("hive/alpha")


class FakeAnswer:
    """What urllib's opener returns: a context manager with a status, headers and a body."""

    def __init__(self, body: bytes, announced: Optional[int] = None) -> None:
        self.status, self.body = 200, body
        self.headers = {} if announced is None else {"Content-Length": str(announced)}

    def __enter__(self) -> "FakeAnswer":
        return self

    def __exit__(self, *details: Any) -> None:
        del details

    def read(self, amount: int) -> bytes:
        return self.body[:amount]


def _http(monkeypatch: pytest.MonkeyPatch, answers: List[Any]) -> Tuple[Any, List[str]]:
    """publish.Http whose opener gives `answers` in turn (an exception is raised), and the URLs it was asked for."""
    asked: List[str] = []

    class Opener:
        def open(self, request: urllib.request.Request, timeout: int) -> Any:
            del timeout
            asked.append(request.full_url)
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

    monkeypatch.setattr(publish.time, "sleep", lambda seconds: None)
    http = publish.Http()
    monkeypatch.setattr(http, "_opener", Opener())
    return http, asked


def _refusal(code: int) -> urllib.error.HTTPError:
    return urllib.error.HTTPError("https://gitlab.example/x", code, "refused", {}, io.BytesIO(b'{"message": "no"}'))  # type: ignore[arg-type]


def test_http_retries_server_errors_and_broken_connections(monkeypatch: pytest.MonkeyPatch) -> None:
    http, asked = _http(monkeypatch, [_refusal(502), urllib.error.URLError("reset"), FakeAnswer(b"ok", announced=2)])
    assert http.get("https://gitlab.example/x") == publish.Response(200, b"ok") and len(asked) == 3


def test_http_returns_a_refusal_at_once_and_a_lasting_server_error_after_three_tries(monkeypatch: pytest.MonkeyPatch) -> None:
    http, asked = _http(monkeypatch, [_refusal(403)])
    assert http.get("https://gitlab.example/x") == publish.Response(403, b'{"message": "no"}') and len(asked) == 1
    http, asked = _http(monkeypatch, [_refusal(503), _refusal(503), _refusal(503)])
    assert http.get("https://gitlab.example/x").status == 503 and len(asked) == 3


def test_http_does_not_take_a_cut_off_answer_for_the_whole_one(monkeypatch: pytest.MonkeyPatch) -> None:
    http, asked = _http(monkeypatch, [FakeAnswer(b"abc", announced=1000), FakeAnswer(b"abcdef", announced=6)])
    assert http.get("https://gitlab.example/x").body == b"abcdef" and len(asked) == 2
    http, _ = _http(monkeypatch, [FakeAnswer(b"abc", announced=1000)] * 3)
    with pytest.raises(publish.PublishError, match="the answer ended after 3 of 1000 bytes"):
        http.get("https://gitlab.example/x?private=1")


def test_http_refuses_an_answer_over_the_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    http, _ = _http(monkeypatch, [FakeAnswer(b"x" * 11)])
    with pytest.raises(publish.PublishError, match="larger than 10 bytes"):
        http.get("https://gitlab.example/x", limit=10)


def test_a_redirect_to_another_host_does_not_carry_the_gitlab_token() -> None:
    handler = publish._NoForeignAuth()  # pylint: disable=protected-access
    request = urllib.request.Request("https://gitlab.example/api/v4/projects/1/jobs/9/artifacts", headers={"JOB-TOKEN": "job-token", "Accept": "*/*"})
    elsewhere = handler.redirect_request(request, io.BytesIO(), 302, "Found", {}, "https://storage.example/artifacts.zip")
    assert elsewhere is not None and "job-token" not in elsewhere.headers.values() and elsewhere.headers.get("Accept") == "*/*"
    same_host = handler.redirect_request(request, io.BytesIO(), 302, "Found", {}, "https://gitlab.example/elsewhere")
    assert same_host is not None and "job-token" in same_host.headers.values()


def test_a_refused_gitlab_call_fails_the_package_not_the_run(tmp_path: Path) -> None:
    api = "https://gitlab.example/api/v4"
    http = FakeHttp({
        f"{api}/projects/hive%2Falpha/repository/tags/1.5.0": (200, json.dumps({"name": "1.5.0", "protected": True, "commit": {"id": "c" * 40}}).encode()),
        f"{api}/projects/hive%2Falpha/pipelines?ref=1.5.0&per_page=100&page=1": (403, b'{"message": "403 Forbidden"}'),
    })
    services = publish.Services(publish.GitLab(http, api, {}), FakeIndex(), FakeUploader({}))
    plan = publish.plan_package(services, ALPHA, RELEASE, tmp_path)
    assert len(plan.errors) == 1 and "cannot read the pipelines of hive/alpha: HTTP 403" in plan.errors[0]


def test_pypi_file_hashes_are_read_from_the_json_api() -> None:
    body = json.dumps({"urls": [{"filename": ALPHA_WHEEL, "digests": {"sha256": "a" * 64}}]}).encode()
    http = FakeHttp({"https://pypi.org/pypi/hiveio-alpha/1.5.0/json": (200, body), "https://pypi.org/pypi/hiveio-alpha/9/json": (503, b"")})
    index = publish.Index(http)
    assert index.files("hiveio-alpha", "1.5.0") == {ALPHA_WHEEL: "a" * 64}
    assert index.files("hiveio-alpha", "1.5.1") == {}
    with pytest.raises(publish.PublishError, match="HTTP 503"):
        index.files("hiveio-alpha", "9")
    assert all(headers == {} for _, headers in http.requests), "PyPI never sees a GitLab token"


_Loader: Any = type("_Loader", (yaml.SafeLoader,), {})
_Loader.add_constructor("!reference", lambda loader, node: loader.construct_sequence(node))


def test_the_job_exists_only_on_a_protected_tag_is_manual_and_takes_its_token_when_run() -> None:
    config = yaml.load((ROOT / ".gitlab-ci.yml").read_text(), Loader=_Loader)
    job = config["publish_pypi"]
    assert job["rules"][1:] == [{"if": '$CI_COMMIT_TAG && $CI_COMMIT_REF_PROTECTED == "true"', "when": "manual", "allow_failure": True}]
    assert len(job["rules"]) == 2, "one manual rule after the renovate exclusion, nothing else starts the job"
    assert "when" not in job and job["interruptible"] is False and job["retry"] == 0 and job["resource_group"] == "publish_pypi"
    assert job["needs"] == [], "no job hands this one variables through a dotenv report"
    assert "PUBLISH_PYPI_TOKEN" in job["manual_confirmation"]
    # the image that gets the token is named by digest, and publishing by hand names the same one
    assert re.fullmatch(r"registry\.gitlab\.syncad\.com/hive/common-ci-configuration/python-test-tools:develop@sha256:[0-9a-f]{64}", job["image"])
    assert job["image"] in (ROOT / "pypi-publish" / "README.md").read_text()
    # one call; a before_script would be a second place that has to be repeated when publishing by hand
    assert job["script"] == ["scripts/bash/pypi-publish.sh"] and "before_script" not in job
    # the token is a variable of the manual job: no pipeline-level variable, no default
    assert not [name for name in config["variables"] if name.startswith("PUBLISH_")]
    assert "PUBLISH_PYPI_TOKEN" not in job.get("variables", {})


def test_the_uploader_is_pinned_by_version_and_hash() -> None:
    lines = [line.strip().rstrip("\\").strip() for line in (ROOT / "pypi-publish" / "requirements.txt").read_text().splitlines()]
    requirements = [line for line in lines if line and not line.startswith("#")]
    assert re.fullmatch(r"uv==\d+\.\d+\.\d+", requirements[0])
    assert len(requirements) >= 2 and all(re.fullmatch(r"--hash=sha256:[0-9a-f]{64}", line) for line in requirements[1:])


WRAPPER = ROOT / "scripts" / "bash" / "pypi-publish.sh"


def _wrapper(tmp_path: Path, arguments: Sequence[str], environment: Dict[str, str], dirty: bool = False) -> "subprocess.CompletedProcess[str]":
    """Runs the wrapper with stand-ins for pip, python3 and git, which report how they were called."""
    tools = tmp_path / "tools"
    tools.mkdir(exist_ok=True)
    stand_ins = {
        "pip": 'echo "pip $*"',
        "python3": 'echo "python3 $* tag=${CI_COMMIT_TAG:-} sha=${CI_COMMIT_SHA:-} api=${CI_API_V4_URL:-} this=${CI_PROJECT_PATH:-}"',
        "git": 'case "$1" in rev-parse) echo 0123456789abcdef0123456789abcdef01234567 ;; status) ' + ('echo " M pypi-publish/packages.json"' if dirty else "true") + " ;; esac",
    }
    for name, body in stand_ins.items():
        tool = tools / name
        tool.write_text(f"#!/bin/bash\n{body}\n")
        tool.chmod(0o755)
    return subprocess.run([str(WRAPPER), *arguments], env={"PATH": f"{tools}:/usr/bin:/bin", **environment}, text=True,
                          capture_output=True, check=False)


def test_the_wrapper_is_executable_and_keeps_the_token_off_every_command_line() -> None:
    assert os.access(WRAPPER, os.X_OK)
    text = WRAPPER.read_text()
    assert "--require-hashes" in text and "--requirement=pypi-publish/requirements.txt" in text
    assert all("PUBLISH_PYPI_TOKEN" not in line or line.lstrip().startswith(("#", "if ")) for line in text.splitlines())


def test_in_a_job_the_wrapper_installs_uv_and_runs_the_script_with_the_jobs_own_variables(tmp_path: Path) -> None:
    done = _wrapper(tmp_path, [], {"CI_JOB_TOKEN": "job-token", "CI_COMMIT_TAG": RELEASE, "CI_API_V4_URL": "https://gitlab.example/api/v4"})
    assert done.returncode == 0, done.stderr
    install, script = done.stdout.splitlines()
    assert install.startswith("pip install") and "--require-hashes" in install
    assert script == f"python3 scripts/python/pypi-publish.py tag={RELEASE} sha= api=https://gitlab.example/api/v4 this="


def test_outside_a_job_the_wrapper_takes_the_release_from_its_argument_and_the_commit_from_the_checkout(tmp_path: Path) -> None:
    done = _wrapper(tmp_path, [RELEASE], {"GITLAB_TOKEN": "personal-token", "PUBLISH_PYPI_TOKEN": FAKE_TOKEN})
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines()[-1] == (f"python3 scripts/python/pypi-publish.py tag={RELEASE} "
                                           f"sha=0123456789abcdef0123456789abcdef01234567 api=https://gitlab.syncad.com/api/v4 this={THIS}")
    assert FAKE_TOKEN not in done.stdout + done.stderr


@pytest.mark.parametrize("arguments, environment, dirty, message", [
    ([RELEASE], {"CI_JOB_TOKEN": "job-token"}, False, "call this script without arguments"),
    ([], {"GITLAB_TOKEN": "personal-token"}, False, "usage:"),
    ([RELEASE], {}, False, "GITLAB_TOKEN is not set"),
    ([RELEASE], {"GITLAB_TOKEN": "personal-token", "PUBLISH_PYPI_TOKEN": FAKE_TOKEN}, True, "uncommitted changes"),
])
def test_the_wrapper_refuses_a_wrong_call_before_anything_is_installed(tmp_path: Path, arguments: List[str], environment: Dict[str, str],
                                                                       dirty: bool, message: str) -> None:
    done = _wrapper(tmp_path, arguments, environment, dirty)
    assert done.returncode == 1 and message in done.stderr and done.stdout == "" and FAKE_TOKEN not in done.stderr


def test_a_trial_run_by_hand_may_come_from_a_changed_checkout(tmp_path: Path) -> None:
    done = _wrapper(tmp_path, [RELEASE], {"GITLAB_TOKEN": "personal-token"}, dirty=True)
    assert done.returncode == 0 and "python3 scripts/python/pypi-publish.py" in done.stdout
