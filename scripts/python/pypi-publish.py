#!/usr/bin/env python3
'''
Publishes the Python packages listed in pypi-publish/packages.json to PyPI from
the artifacts of their projects' protected tag pipelines (docs/pypi-publishing.md).

  scripts/bash/pypi-publish.sh            in the publish_pypi job
  scripts/bash/pypi-publish.sh <release>  outside a job, from a checkout of the tag

Run through scripts/bash/pypi-publish.sh, which installs the pinned uv first: by
the manual publish_pypi job, which exists only in the pipeline of a protected tag
of this repository, or by hand in the job's image. The tag is the release:
X = CI_COMMIT_TAG.
For every package, in the order of the list:

  1. its project must have the protected tag X, or else a protected tag
     ccc-alias-X whose commit carries exactly one other protected tag, the
     project's own version tag (a project that numbers its releases itself);
  2. the files are the wheels and sdists directly in the package's artifactPath,
     in the artifacts of the listed jobs of the version tag's pipeline, never of
     the alias's pipeline;
  3. every file's version must equal the version tag (PEP 440), and PyPI must not
     hold a file of the same name with another sha256;
  4. a package whose artifacts have expired, but whose version PyPI already has,
     is left as it is: the plan lists PyPI's files and says they were not compared.

Every check of every package runs before the first upload; one failure uploads
nothing. Before them: the tag X of this repository must name a commit of its
default branch.

Inputs, all from the environment:
  CI_COMMIT_TAG       the release
  PUBLISH_PYPI_TOKEN  a one-time PyPI API token, given when the manual job is
                      run. Without it this is a trial run: every check, the
                      plan, no upload. With it the files PyPI lacks are uploaded
                      with `uv publish`, which gets the token in its environment
                      only: it is never on a command line and never printed.
  CI_API_V4_URL       GitLab's API
  CI_JOB_TOKEN        reads GitLab (in a job); GITLAB_TOKEN, a personal token,
                      does the same outside a job.
  CI_COMMIT_REF_PROTECTED  in a job: uploading needs "true".
  CI_PROJECT_PATH,    outside a job: this repository on GitLab and the commit
  CI_COMMIT_SHA       checked out. Uploading needs the commit to be the one of
                      the protected tag X of this repository.

Exit 1 on any failure.
'''
import dataclasses
import hashlib
import io
import json
import os
import posixpath
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Callable, Dict, List, Mapping, NamedTuple, Optional, Sequence, Tuple

ROOT = Path(__file__).resolve().parent.parent.parent
PACKAGES_FILE = ROOT / "pypi-publish" / "packages.json"
TOKEN_VARIABLE = "PUBLISH_PYPI_TOKEN"
ALIAS_PREFIX = "ccc-alias-"
DOCS = "docs/pypi-publishing.md"
PYPI_HOST = "pypi.org"
PYPI_JSON_URL = "https://pypi.org/pypi"
PYPI_UPLOAD_URL = "https://upload.pypi.org/legacy/"
PYPI_PROJECT_URL = "https://pypi.org/project"

_RED = "\033[1;31m"
_CLEAR = "\033[0m"
_MAX_ARCHIVE_BYTES = 1024 * 1024 * 1024
_TIMEOUT = 120
_MAX_PAGES = 50
_VERIFY_RETRIES = 24
_VERIFY_DELAY = 10
# A PyPI API token is "pypi-" followed by a long base64url string.
_TOKEN_PATTERN = re.compile(r"pypi-[A-Za-z0-9_\-]{16,}")
_DIST_FILE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+\-]{0,199}\.(?:whl|tar\.gz)")
_VERSION = re.compile(
    r"v?(?:(?P<epoch>[0-9]+)!)?(?P<release>[0-9]+(?:\.[0-9]+)*)"
    r"(?:[-_.]?(?P<pre_l>alpha|a|beta|b|preview|pre|c|rc)[-_.]?(?P<pre_n>[0-9]+)?)?"
    r"(?P<post>-(?P<post_n1>[0-9]+)|[-_.]?(?:post|rev|r)[-_.]?(?P<post_n2>[0-9]+)?)?"
    r"(?P<dev>[-_.]?dev[-_.]?(?P<dev_n>[0-9]+)?)?"
    r"(?:\+(?P<local>[a-z0-9]+(?:[-_.][a-z0-9]+)*))?",
    re.IGNORECASE)
_PRE_LETTERS = {"alpha": "a", "a": "a", "beta": "b", "b": "b", "c": "rc", "pre": "rc", "preview": "rc", "rc": "rc"}

# What a file's `result` says once the checks are done.
TO_UPLOAD = f"not on {PYPI_HOST}: to upload"
ALREADY_PUBLISHED = f"already on {PYPI_HOST} with the same sha256: nothing to upload"
VERIFIED = "uploaded and verified"


class PublishError(Exception):
    """A failure that stops the run; its text is shown to the maintainer."""


class ArtifactsExpired(PublishError):
    """The artifacts of a release job are gone. Not a failure for a package whose version PyPI already has."""


class Package(NamedTuple):
    """One entry of pypi-publish/packages.json."""
    name: str
    project: str
    jobs: Tuple[str, ...]
    artifact_path: str


class Source(NamedTuple):
    """The tags a package's files come from: the tag found for the release, and the version tag it stands for."""
    found: str
    version_tag: str
    commit: str

    @property
    def is_alias(self) -> bool:
        """Whether the release was found under ccc-alias-X instead of X."""
        return self.found != self.version_tag


@dataclasses.dataclass
class DistFile:
    """A distribution file taken from a job's artifacts."""
    name: str
    sha256: str
    path: Path
    result: str = "not checked"


@dataclasses.dataclass
class PackagePlan:
    """What the run found for, and did with, one package."""
    package: Package
    source: Optional[Source] = None
    pipeline: Optional[Mapping[str, Any]] = None
    jobs: List[Mapping[str, Any]] = dataclasses.field(default_factory=list)
    files: List[DistFile] = dataclasses.field(default_factory=list)
    errors: List[str] = dataclasses.field(default_factory=list)
    notes: List[str] = dataclasses.field(default_factory=list)


def normalized_name(name: str) -> str:
    """The PEP 503 form of a distribution name."""
    return re.sub(r"[-_.]+", "-", name).lower()


def version_key(text: str) -> Optional[Tuple[Any, ...]]:
    """The PEP 440 identity of a version or tag (`1.28.10-rc0` and `v1.28.10rc0` give the same key), None when `text` is not a version."""
    match = _VERSION.fullmatch(text.strip())
    if not match:
        return None
    release = [int(part) for part in match["release"].split(".")]
    while len(release) > 1 and release[-1] == 0:
        release.pop()
    pre = (_PRE_LETTERS[match["pre_l"].lower()], int(match["pre_n"] or 0)) if match["pre_l"] else None
    post = int(match["post_n1"] or match["post_n2"] or 0) if match["post"] else None
    dev = int(match["dev_n"] or 0) if match["dev"] else None
    local = re.sub(r"[-_]", ".", match["local"].lower()) if match["local"] else None
    return (int(match["epoch"] or 0), tuple(release), pre, post, dev, local)


def same_version(left: str, right: str) -> bool:
    """Whether two version spellings name the same PEP 440 version."""
    key = version_key(left)
    return key is not None and key == version_key(right)


def distribution_of(filename: str) -> Optional[Tuple[str, str]]:
    """The (normalized distribution name, version) a wheel or sdist file name states, None for another name."""
    if filename.endswith(".whl"):
        parts = filename[:-len(".whl")].split("-")
        if len(parts) not in (5, 6):
            return None
        return normalized_name(parts[0]), parts[1]
    if filename.endswith(".tar.gz"):
        name, separator, version = filename[:-len(".tar.gz")].rpartition("-")
        return (normalized_name(name), version) if separator and name else None
    return None


def load_packages(path: Path) -> List[Package]:
    """The packages of the static configuration `path`, in publication order."""
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
        entries = document["packages"]
    except (OSError, ValueError, KeyError, TypeError) as error:
        raise PublishError(f"{path}: cannot read the package list: {error}") from error
    packages: List[Package] = []
    for entry in entries:
        unknown = set(entry) - {"name", "project", "jobs", "artifactPath"}
        if unknown:
            raise PublishError(f"{path}: unknown key(s) {sorted(unknown)} in {entry.get('name', entry)!r}")
        try:
            package = Package(entry["name"], entry["project"], tuple(entry["jobs"]), entry["artifactPath"].strip("/"))
        except (KeyError, TypeError, AttributeError) as error:
            raise PublishError(f"{path}: {entry!r} needs name, project, jobs (a list) and artifactPath") from error
        if not package.jobs or not all(isinstance(value, str) and value for value in (package.name, package.project, *package.jobs)):
            raise PublishError(f"{path}: {package.name!r} needs a name, a project and at least one job name")
        packages.append(package)
    names = [normalized_name(package.name) for package in packages]
    for name in names:
        if names.count(name) > 1:
            raise PublishError(f"{path}: package {name} is listed twice")
    if not packages:
        raise PublishError(f"{path}: the package list is empty")
    return packages


def redact(text: str, token: str = "") -> str:
    """`text` without `token` and without anything shaped like a PyPI token."""
    if token:
        text = text.replace(token, "[REDACTED]")
    return _TOKEN_PATTERN.sub("[REDACTED]", text)


class Response(NamedTuple):
    """An HTTP answer: status and body (error bodies included)."""
    status: int
    body: bytes


class _NoForeignAuth(urllib.request.HTTPRedirectHandler):
    """Follows redirects, but never forwards the GitLab token to another host."""

    def redirect_request(self, req: urllib.request.Request, fp: Any, code: int, msg: str, headers: Any,  # pylint: disable=R0913,R0917
                         newurl: str) -> Optional[urllib.request.Request]:
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None and urllib.parse.urlsplit(newurl).netloc != urllib.parse.urlsplit(req.full_url).netloc:
            for header in ("Job-token", "Private-token"):
                new.headers.pop(header, None)
        return new


class Http:  # pylint: disable=too-few-public-methods
    """The only network access of the script besides `uv publish`: GET a URL."""

    def __init__(self) -> None:
        self._opener = urllib.request.build_opener(_NoForeignAuth())

    def get(self, url: str, headers: Optional[Mapping[str, str]] = None, limit: int = _MAX_ARCHIVE_BYTES) -> Response:
        """GET `url`; an HTTP error status is returned, not raised. PublishError when the server cannot be reached."""
        request = urllib.request.Request(url, headers=dict(headers or {}))
        for attempt in range(3):
            try:
                with self._opener.open(request, timeout=_TIMEOUT) as answer:
                    body = answer.read(limit + 1)
                    if len(body) > limit:
                        raise PublishError(f"{url.split('?')[0]}: the answer is larger than {limit} bytes")
                    announced = answer.headers.get("Content-Length", "")
                    if announced.isdigit() and int(announced) != len(body):
                        raise OSError(f"the answer ended after {len(body)} of {announced} bytes")
                    return Response(answer.status, body)
            except urllib.error.HTTPError as error:
                if error.code < 500 or attempt == 2:
                    return Response(error.code, error.read(4096))
            except (urllib.error.URLError, OSError) as error:
                if attempt == 2:
                    raise PublishError(f"{url.split('?')[0]}: {error}") from error
            time.sleep(2 * (attempt + 1))
        raise AssertionError("unreachable")


def _message(response: Response) -> str:
    try:
        return str(json.loads(response.body).get("message", ""))[:300]
    except (ValueError, AttributeError):
        return ""


def _json(body: bytes, what: str) -> Any:
    try:
        return json.loads(body)
    except ValueError as error:
        raise PublishError(f"cannot read {what}: the answer is not JSON") from error


class GitLab:
    """Read access to GitLab's REST API, as far as the publisher needs it."""

    def __init__(self, http: Http, api_url: str, headers: Mapping[str, str]) -> None:
        self._http, self._api, self._headers = http, api_url.rstrip("/"), dict(headers)

    def _get(self, path: str, what: str, public: bool = False) -> Optional[bytes]:
        response = self._http.get(self._api + path, self._headers)
        if public and self._headers and response.status in (401, 403):
            # GitLab takes a job token on some endpoints only; what a public project shows everyone is asked without one
            response = self._http.get(self._api + path, {})
        # GitLab also answers 404 for a project the token may not see: that is not "no such tag"
        if response.status == 404 and "Project Not Found" not in _message(response):
            return None
        if response.status != 200:
            raise PublishError(f"cannot read {what}: HTTP {response.status} {_message(response)} (see 'Required settings' in {DOCS})")
        return response.body

    def _list(self, path: str, what: str, public: bool = False) -> List[Dict[str, Any]]:
        items: List[Dict[str, Any]] = []
        for page in range(1, _MAX_PAGES + 1):
            body = self._get(f"{path}{'&' if '?' in path else '?'}per_page=100&page={page}", what, public)
            chunk = _json(body, what) if body else []
            items += chunk
            if len(chunk) < 100:
                return items
        raise PublishError(f"cannot read {what}: more than {_MAX_PAGES * 100} entries")

    @staticmethod
    def _project(project: str) -> str:
        return "/projects/" + urllib.parse.quote(project, safe="")

    def tags(self, project: str) -> List[Dict[str, Any]]:
        """Every tag of `project`."""
        return self._list(f"{self._project(project)}/repository/tags", f"the tags of {project}")

    def tag(self, project: str, name: str) -> Optional[Dict[str, Any]]:
        """One tag of `project`, None when it does not exist."""
        what = f"tag {name} of {project}"
        body = self._get(f"{self._project(project)}/repository/tags/{urllib.parse.quote(name, safe='')}", what)
        return _json(body, what) if body else None

    def default_branch(self, project: str) -> str:
        """The name of the default branch of `project`."""
        what = f"project {project}"
        body = self._get(self._project(project), what, public=True)
        name = _json(body, what).get("default_branch") if body else None
        if not name:
            raise PublishError(f"cannot read the default branch of {project}")
        return str(name)

    def branches_with(self, project: str, commit: str) -> List[str]:
        """The names of the branches of `project` that contain `commit`."""
        what = f"the branches with commit {commit[:8]} of {project}"
        found = self._list(f"{self._project(project)}/repository/commits/{commit}/refs?type=branch", what, public=True)
        return [str(one["name"]) for one in found]

    def pipelines(self, project: str, ref: str) -> List[Dict[str, Any]]:
        """The pipelines of `project` whose ref is named `ref` (a tag or a branch of that name), newest first."""
        found = self._list(f"{self._project(project)}/pipelines?ref={urllib.parse.quote(ref, safe='')}", f"the pipelines of {project}")
        return sorted(found, key=lambda pipeline: pipeline["id"], reverse=True)

    def pipeline(self, project: str, pipeline: int) -> Optional[Dict[str, Any]]:
        """One pipeline with its details (among them `tag`: whether it ran for a tag), None when it does not exist."""
        what = f"pipeline {pipeline} of {project}"
        body = self._get(f"{self._project(project)}/pipelines/{pipeline}", what)
        return _json(body, what) if body else None

    def jobs(self, project: str, pipeline: int) -> List[Dict[str, Any]]:
        """The jobs of a pipeline (the latest run of each)."""
        return self._list(f"{self._project(project)}/pipelines/{pipeline}/jobs", f"the jobs of pipeline {pipeline} of {project}")

    def artifacts(self, project: str, job: int) -> Optional[bytes]:
        """The artifacts archive of a job, None when GitLab no longer has it."""
        return self._get(f"{self._project(project)}/jobs/{job}/artifacts", f"the artifacts of job {job} of {project}")


class Index:  # pylint: disable=too-few-public-methods
    """What PyPI (its JSON API) already has."""

    def __init__(self, http: Http) -> None:
        self._http = http

    def files(self, name: str, version: str) -> Dict[str, str]:
        """File name -> sha256 of the files of `name` `version` on PyPI (empty when it has none)."""
        url = f"{PYPI_JSON_URL}/{urllib.parse.quote(name)}/{urllib.parse.quote(version)}/json"
        response = self._http.get(url, limit=16 * 1024 * 1024)
        if response.status == 404:
            return {}
        what = f"{name} {version} from {PYPI_HOST}"
        if response.status != 200:
            raise PublishError(f"cannot read {what}: HTTP {response.status}")
        return {item["filename"]: item["digests"]["sha256"] for item in _json(response.body, what).get("urls", [])}


def uv_publish(path: Path, token: str) -> Tuple[bool, str]:
    """Upload one file to PyPI with `uv publish`, which reads the metadata from the file itself.

    The token reaches uv through UV_PUBLISH_TOKEN only. Returns (succeeded, uv's output without the token).
    """
    command = ["uv", "publish", "--no-config", "--trusted-publishing", "never", "--publish-url", PYPI_UPLOAD_URL, str(path)]
    try:
        done = subprocess.run(command, env={**os.environ, "UV_PUBLISH_TOKEN": token}, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              text=True, check=False)
    except OSError as error:
        return False, f"cannot run uv: {error}"
    return done.returncode == 0, redact(done.stdout, token)


class Services(NamedTuple):
    """Everything a run reaches the outside world through (replaced by stand-ins in the tests)."""
    gitlab: GitLab
    pypi: Index
    uploader: Callable[[Path, str], Tuple[bool, str]] = uv_publish


def resolve_source(gitlab: GitLab, project: str, release: str) -> Source:
    """The protected tags of `project` that stand for `release`.

    Tag `release` itself when the project has it; otherwise tag ccc-alias-`release`,
    which only points: the version tag is the one other protected tag on its commit.
    """
    tag = gitlab.tag(project, release)
    if tag is not None:
        if tag.get("protected") is not True:
            raise PublishError(f"tag {release} of {project} is not protected")
        return Source(release, release, tag["commit"]["id"])
    alias_name = ALIAS_PREFIX + release
    alias = gitlab.tag(project, alias_name)
    if alias is None:
        raise PublishError(f"{project} has neither tag {release} nor tag {alias_name}: tag the release there, or remove the package from "
                           f"the package list before tagging this repository")
    if alias.get("protected") is not True:
        raise PublishError(f"tag {alias_name} of {project} is not protected")
    commit = alias["commit"]["id"]
    # another release's alias on the same commit points too, it is not a version tag
    others = [one for one in gitlab.tags(project) if one["commit"]["id"] == commit and not one["name"].startswith(ALIAS_PREFIX)]
    versions = [one for one in others if one.get("protected") is True]
    if len(versions) > 1:
        names = ", ".join(sorted(one["name"] for one in versions))
        raise PublishError(f"the commit of tag {alias_name} of {project} ({commit[:8]}) carries {len(versions)} other protected tags "
                           f"({names}): which one is the version is ambiguous")
    if not versions:
        unprotected = ", ".join(sorted(one["name"] for one in others))
        raise PublishError(f"the commit of tag {alias_name} of {project} ({commit[:8]}) carries no other protected tag: the alias must sit on "
                           f"the commit of the project's protected version tag"
                           + (f" (unprotected tags there: {unprotected})" if unprotected else ""))
    return Source(alias_name, versions[0]["name"], commit)


def _tag_pipeline(gitlab: GitLab, package: Package, source: Source) -> Mapping[str, Any]:
    """The newest pipeline that ran for the version tag at the tag's commit."""
    name = source.version_tag
    for candidate in gitlab.pipelines(package.project, name):
        if candidate.get("ref") != name or candidate.get("sha") != source.commit:
            continue
        # a branch may carry the tag's name: only the pipeline's details say what it ran for
        pipeline = gitlab.pipeline(package.project, candidate["id"])
        if pipeline is not None and pipeline.get("tag") is True and pipeline.get("ref") == name and pipeline.get("sha") == source.commit:
            return pipeline
    raise PublishError(f"{package.project} has no pipeline of tag {name} at the tag's commit {source.commit[:8]}: wait for the tag's "
                       f"pipeline, or start one on the tag")


def _release_jobs(gitlab: GitLab, package: Package, source: Source, pipeline: Mapping[str, Any]) -> List[Mapping[str, Any]]:
    """The listed jobs of the version tag's pipeline, each successful."""
    name, number = source.version_tag, pipeline["id"]
    jobs = gitlab.jobs(package.project, number)
    if not jobs:
        raise PublishError(f"pipeline {number} of tag {name} of {package.project} shows no jobs: this job's token cannot read them "
                           f"(see 'Required settings' in {DOCS})")
    chosen: List[Mapping[str, Any]] = []
    for job_name in package.jobs:
        # the job must be the tag pipeline's own: a tag build, of this tag, in this pipeline
        mine = [job for job in jobs if job.get("name") == job_name and job.get("tag") is True and job.get("ref") == name
                and (job.get("pipeline") or {}).get("id") == number]
        if len(mine) != 1:
            raise PublishError(f"pipeline {number} of tag {name} of {package.project} has {len(mine)} jobs named '{job_name}' built from the tag")
        if mine[0].get("status") != "success":
            raise PublishError(f"job '{job_name}' (#{mine[0]['id']}) of pipeline {number} of tag {name} of {package.project} is "
                               f"{mine[0].get('status')}, not success")
        chosen.append(mine[0])
    return chosen


def _files_of_job(gitlab: GitLab, package: Package, source: Source, job: Mapping[str, Any], directory: Path) -> List[DistFile]:
    """Download a job's artifacts and keep the wheels and sdists directly in the package's artifactPath."""
    where = f"job '{job['name']}' (#{job['id']}) of tag {source.version_tag} of {package.project}"
    expired = (f"the artifacts of {where} have expired (expiry {job.get('artifacts_expire_at') or 'unknown'}): start a new pipeline on tag "
               f"{source.version_tag} in {package.project} to build them again, then run this job again")
    if not any(item.get("file_type") == "archive" for item in job.get("artifacts") or []):
        raise ArtifactsExpired(expired)
    archive = gitlab.artifacts(package.project, job["id"])
    if archive is None:
        raise ArtifactsExpired(expired)
    found: List[DistFile] = []
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as bundle:
            for member in bundle.infolist():
                folder, name = posixpath.split(member.filename)
                if folder != package.artifact_path or not _DIST_FILE.fullmatch(name):
                    continue
                if member.file_size > _MAX_ARCHIVE_BYTES:
                    raise PublishError(f"{name} in the artifacts of {where} is larger than {_MAX_ARCHIVE_BYTES} bytes")
                if any(item.name == name for item in found):
                    raise PublishError(f"the artifacts of {where} hold {name} twice")
                data = bundle.read(member)
                (directory / name).write_bytes(data)
                found.append(DistFile(name, hashlib.sha256(data).hexdigest(), directory / name))
    except zipfile.BadZipFile as error:
        raise PublishError(f"the artifacts of {where} are not a zip archive") from error
    if not found:
        raise PublishError(f"the artifacts of {where} have no wheel or sdist in {package.artifact_path}/")
    return found


def _check_files(plan: PackagePlan, version_tag: str, published: Mapping[str, str]) -> None:
    """Every check of a package's files; faults go to plan.errors, each file's state to its result."""
    for item in plan.files:
        stated = distribution_of(item.name)
        if stated is None or stated[0] != normalized_name(plan.package.name):
            plan.errors.append(f"{item.name} is not a file of {plan.package.name}")
        elif not same_version(stated[1], version_tag):
            plan.errors.append(f"{item.name} has version {stated[1]}, not the version of tag {version_tag}")
        if item.name in published and published[item.name] != item.sha256:
            item.result = f"on {PYPI_HOST} with ANOTHER sha256"
            plan.errors.append(f"{PYPI_HOST} already has {item.name} with another sha256 ({published[item.name]}, built file: {item.sha256})")
        else:
            item.result = ALREADY_PUBLISHED if item.name in published else TO_UPLOAD


def _published_without_artifacts(services: Services, plan: PackagePlan) -> bool:
    """Whether PyPI already has the version of a package whose artifacts have expired; then there is nothing to publish.

    A release often carries a package that did not change since an earlier one, and its artifacts are gone by then.
    The files PyPI has are listed in the plan; they cannot be compared with the tag's build any more.
    """
    assert plan.source is not None
    version = re.sub(r"^v", "", plan.source.version_tag, flags=re.IGNORECASE)
    try:
        published = services.pypi.files(plan.package.name, version)
    except PublishError as error:
        plan.errors.append(str(error))
        return True
    if not published:
        return False
    plan.files = []
    plan.notes.append(f"the artifacts of the tag's jobs have expired and {PYPI_HOST} already has version {version}: nothing to publish. "
                      "These files were not compared with the tag's build:")
    plan.notes += [f"  {name}  sha256 {digest}" for name, digest in sorted(published.items())]
    return True


def plan_package(services: Services, package: Package, release: str, work: Path) -> PackagePlan:
    """Resolve the tags of one package, fetch its files and run every check; faults are collected in the plan."""
    gitlab, plan = services.gitlab, PackagePlan(package)
    try:
        plan.source = resolve_source(gitlab, package.project, release)
        if version_key(plan.source.version_tag) is None:
            raise PublishError(f"tag {plan.source.version_tag} of {package.project} is not a version (PEP 440)")
        plan.pipeline = _tag_pipeline(gitlab, package, plan.source)
        plan.jobs = _release_jobs(gitlab, package, plan.source, plan.pipeline)
        directory = work / normalized_name(package.name)
        directory.mkdir(parents=True, exist_ok=True)
        for job in plan.jobs:
            for item in _files_of_job(gitlab, package, plan.source, job, directory):
                same = [other for other in plan.files if other.name == item.name]
                if same and same[0].sha256 != item.sha256:
                    raise PublishError(f"two jobs of tag {plan.source.version_tag} built {item.name} with different content")
                if not same:
                    plan.files.append(item)
        plan.files.sort(key=lambda item: item.name)
        versions = sorted({stated[1] for stated in map(distribution_of, (item.name for item in plan.files)) if stated})
        published: Dict[str, str] = {}
        for version in versions:
            published.update(services.pypi.files(package.name, version))
        _check_files(plan, plan.source.version_tag, published)
    except ArtifactsExpired as error:
        if not _published_without_artifacts(services, plan):
            plan.errors.append(str(error))
    except PublishError as error:
        plan.errors.append(str(error))
    return plan


def upload_all(plans: Sequence[PackagePlan], services: Services, token: str, sleep: Callable[[float], None] = time.sleep) -> bool:
    """Upload, in configuration order, every file PyPI lacks, reading each one's sha256 back from PyPI.

    Stops at the first failure (later files stay "not attempted"). Returns whether everything succeeded.
    """
    pending = [(plan, item) for plan in plans for item in plan.files if item.result == TO_UPLOAD]
    for plan, item in pending:
        item.result = "not attempted"
    for plan, item in pending:
        print(f"Uploading {item.name} to {PYPI_HOST} ...", flush=True)
        succeeded, output = services.uploader(item.path, token)
        print(redact(output, token).rstrip(), flush=True)
        if not succeeded:
            item.result = "UPLOAD FAILED"
            return False
        version = (distribution_of(item.name) or ("", ""))[1]
        seen: Optional[str] = None
        for attempt in range(_VERIFY_RETRIES):
            try:
                seen = services.pypi.files(plan.package.name, version).get(item.name)
            except PublishError as error:
                print(f"{error}; trying again", flush=True)
            if seen is not None:
                break
            if attempt + 1 < _VERIFY_RETRIES:
                sleep(_VERIFY_DELAY)
        if seen != item.sha256:
            item.result = (f"SHA256 MISMATCH on {PYPI_HOST}: {seen}" if seen
                           else f"uploaded, but {PYPI_HOST} does not list it yet: check by hand")
            return False
        item.result = VERIFIED
    return True


def print_plan(plans: Sequence[PackagePlan], release: str, title: str) -> None:
    """Package by package: the tags, the pipeline, the jobs, the files with their sha256 and state, the faults."""
    print(f"\n==== {title}: release {release} ====")
    for plan in plans:
        print(f"{plan.package.name} (built by {plan.package.project}): {'FAILED' if plan.errors else 'ok'}")
        if plan.source:
            points_to = f" -> version tag {plan.source.version_tag}" if plan.source.is_alias else ""
            print(f"    tag       {plan.source.found}{points_to} (commit {plan.source.commit[:8]})")
        if plan.pipeline:
            print(f"    pipeline  {plan.pipeline['id']} ({plan.pipeline.get('status', '?')}) {plan.pipeline.get('web_url', '')}".rstrip())
        for job in plan.jobs:
            expiry = f"artifacts expire {job['artifacts_expire_at']}" if job.get("artifacts_expire_at") else "artifacts do not expire"
            print(f"    job       {job['name']} (#{job['id']}), {expiry}")
        for item in plan.files:
            print(f"    file      {item.name}\n              sha256 {item.sha256}\n              {item.result}")
        for note in plan.notes:
            print(f"    note      {note}")
        for error in plan.errors:
            print(f"    {_RED}ERROR: {redact(error)}{_CLEAR}")


def _print_links(plans: Sequence[PackagePlan]) -> None:
    print(f"\nVersions on {PYPI_HOST}:")
    for plan in plans:
        names = (item.name for item in plan.files if item.result in (VERIFIED, ALREADY_PUBLISHED))
        for version in sorted({stated[1] for stated in map(distribution_of, names) if stated}):
            print(f"    {PYPI_PROJECT_URL}/{plan.package.name}/{version}/")


def _print_next_step(plans: Sequence[PackagePlan], in_job: bool) -> None:
    count = sum(item.result == TO_UPLOAD for plan in plans for item in plan.files)
    if not count:
        print(f"\nEvery file of this release is already on {PYPI_HOST} with the same sha256: there is nothing left to publish.")
        return
    print(f"\nThis was a trial run: nothing was uploaded. To publish the {count} file(s) marked 'to upload':\n"
          f"  1. On {PYPI_HOST} create an API token for this publication only (Account settings > API tokens). It must cover\n"
          f"     every package above.\n"
          + (f"  2. Run this job again with the CI/CD variable {TOKEN_VARIABLE} set to that token: on this job's page select\n"
             f"     'Retry job with modified values' (the arrow next to Retry), add the variable, select 'Run job again'.\n"
             f"     Do not put the token anywhere else.\n" if in_job else
             f"  2. Run the same command again with the environment variable {TOKEN_VARIABLE} set to that token. Read it into\n"
             f"     the variable (read -rs {TOKEN_VARIABLE}); do not put it on a command line or in a file.\n") +
          f"  3. Revoke the token on {PYPI_HOST} as soon as that run has finished.\n"
          f"Details: {DOCS}.")


def _require_upload_context(token: str, environment: Mapping[str, str], gitlab: GitLab, release: str) -> None:
    if not token.startswith("pypi-"):
        raise PublishError(f"{TOKEN_VARIABLE} is not a PyPI API token (those start with pypi-)")
    if environment.get("CI_JOB_TOKEN"):
        # in a job GitLab says whether the ref is protected
        if environment.get("CI_COMMIT_REF_PROTECTED") != "true":
            raise PublishError("publishing runs only on a protected tag of this repository")
        return
    # outside a job (scripts/bash/pypi-publish.sh <release>): the same condition, read from GitLab and the checkout
    this = environment.get("CI_PROJECT_PATH", "").strip()
    if not this:
        raise PublishError("CI_PROJECT_PATH is not set: it names this repository on GitLab")
    tag = gitlab.tag(this, release)
    if tag is None or tag.get("protected") is not True:
        raise PublishError(f"publishing runs only on a protected tag of this repository: {this} has no protected tag {release}")
    commit, checkout = tag["commit"]["id"], environment.get("CI_COMMIT_SHA", "").strip()
    if checkout != commit:
        raise PublishError(f"publishing {release} runs only from the commit of tag {release} of {this} ({commit[:8]}); "
                           f"this checkout is at {checkout[:8] or 'an unknown commit'}")


def _require_release_on_default_branch(gitlab: GitLab, environment: Mapping[str, str], release: str) -> None:
    """The release tag of this repository names a commit of the default branch: the script and the list were reviewed there."""
    this = environment.get("CI_PROJECT_PATH", "").strip()
    tag = gitlab.tag(this, release) if this else None
    if tag is None:
        return  # a trial run outside a job, for a release this repository has no tag of yet
    commit, default = tag["commit"]["id"], gitlab.default_branch(this)
    if default not in gitlab.branches_with(this, commit):
        raise PublishError(f"tag {release} of this repository names commit {commit[:8]}, which is not in the default branch {default}: "
                           f"the release tag belongs on a commit of {default}")


def _publish(environment: Mapping[str, str], services: Services, packages_file: Path, work: Path) -> int:
    token = environment.get(TOKEN_VARIABLE, "").strip()
    packages = load_packages(packages_file)
    release = environment.get("CI_COMMIT_TAG", "").strip()
    if not release:
        raise PublishError("CI_COMMIT_TAG is not set: the release is the tag of this repository the job runs on")
    if token:
        _require_upload_context(token, environment, services.gitlab, release)
    _require_release_on_default_branch(services.gitlab, environment, release)
    print(f"Release {release}: {'publishing to ' + PYPI_HOST if token else 'trial run, nothing will be uploaded'}.", flush=True)
    plans = [plan_package(services, package, release, work) for package in packages]
    if any(plan.errors for plan in plans):
        for item in (item for plan in plans for item in plan.files if item.result == TO_UPLOAD):
            item.result = f"not on {PYPI_HOST}: not uploaded, the checks failed"
        print_plan(plans, release, "Checks failed")
        print(f"\n{_RED}CHECKS FAILED: nothing was uploaded. The errors above say what is missing; {DOCS} says what to do "
              f"about each.{_CLEAR}")
        return 1
    if not token:
        print_plan(plans, release, "Plan")
        _print_next_step(plans, bool(environment.get("CI_JOB_TOKEN")))
        return 0
    succeeded = upload_all(plans, services, token)
    print_plan(plans, release, "Summary")
    if not succeeded:
        print(f"\n{_RED}PUBLICATION STOPPED at the first failed file. Files uploaded before it stay on {PYPI_HOST}; "
              f"running the job again completes the publication.{_CLEAR}")
    _print_links(plans)
    return 0 if succeeded else 1


def run(environment: Mapping[str, str], services: Services, packages_file: Path, work: Path) -> int:
    """One publisher run over the package list in `packages_file`; returns the exit code.

    Without PUBLISH_PYPI_TOKEN in `environment` it is a trial run. With it, the run
    ends with the reminder to revoke the token, whatever happened before.
    """
    token = environment.get(TOKEN_VARIABLE, "").strip()
    try:
        return _publish(environment, services, packages_file, work)
    except PublishError as error:
        print(f"{_RED}ERROR: {redact(str(error), token)}{_CLEAR}", flush=True)
        return 1
    finally:
        if token:
            print(f"\nREVOKE THE TOKEN NOW: delete the API token given as {TOKEN_VARIABLE} in the account settings on {PYPI_HOST}."
                  + (" GitLab keeps the value with this job." if environment.get("CI_JOB_TOKEN") else ""), flush=True)


def main() -> int:
    """Entry point of the publish_pypi job."""
    environment = dict(os.environ)
    # the token lives in this process's memory only, and in the environment handed to uv
    os.environ.pop(TOKEN_VARIABLE, None)
    if environment.get("CI_JOB_TOKEN"):
        headers = {"JOB-TOKEN": environment["CI_JOB_TOKEN"]}
    elif environment.get("GITLAB_TOKEN"):
        headers = {"PRIVATE-TOKEN": environment["GITLAB_TOKEN"]}
    else:
        headers = {}
    if not environment.get("CI_API_V4_URL"):
        print(f"{_RED}ERROR: CI_API_V4_URL is not set: it names the API of the GitLab the projects live on{_CLEAR}")
        return 1
    http = Http()
    services = Services(GitLab(http, environment["CI_API_V4_URL"], headers), Index(http))
    with tempfile.TemporaryDirectory() as work:
        return run(environment, services, PACKAGES_FILE, Path(work))


if __name__ == "__main__":
    sys.exit(main())
