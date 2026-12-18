#!/usr/bin/env python3
'''
Re-syncs the projects listed in pnpm-config/catalog-consumers.txt with this
ccc commit's pnpm catalogs and opens a merge request in each one that is behind.

For every consumer: clone its default branch and point its ccc submodule at this
commit. A monorepo (mode `merge`) gets that commit's pnpm-catalog-sync.py run on
its pnpm-workspace.yaml (as its CI does) and its pnpm-lock.yaml refreshed; a
project symlinking ccc's pnpm-workspace.yaml (mode `symlink`) gets the
pnpm-lock.yaml of every directory with such a symlink refreshed. Lockfiles are
refreshed with `pnpm install --lockfile-only`. When a file changed, the commit
(which also moves the submodule) is force-pushed to the `ccc-catalog-resync`
branch and one merge request to the default branch is opened (or updated) and
set to merge when its pipeline succeeds, unless the consumer is listed with
`no-auto-merge`. When the token may not merge to the default branch (HTTP 401/403
on setting auto-merge) or the merge request has no pipeline at the commit in
time, the consumer still counts as re-synced: its merge request awaits a
maintainer. When `ccc-catalog-resync` already carries the commit's tree it is
not pushed again, so the consumer's pipeline is not restarted. A consumer already in sync gets no commit, and its open re-sync
merge request, if any, is closed. An archived consumer is skipped. Opening the
merge request is retried for a few seconds while GitLab has not yet indexed the
just-pushed branch.

  python3 scripts/python/pnpm-catalog-resync.py [--commit SHA]

The GitLab token (scopes api and write_repository on every consumer) is read
from CATALOG_RESYNC_TOKEN; without it the script says so and exits 0. The pnpm
on PATH must be the version docker-bake.hcl's PNPM_VERSION gives the images.
The summary lists the consumers re-synced and set to auto-merge, those re-synced
awaiting a maintainer, those skipped as archived, and those not re-synced (no up-to-date merge request);
exit 1 when that last list is not empty. A failing consumer does not stop the
others.
'''
import argparse
import json
import os
import posixpath
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, NamedTuple, Optional, Sequence

from pnpm_catalog_consumers import (
    CONSUMERS, MERGE, ROOT, SYNC_SCRIPT, Consumer, ConsumerError, clone, git, git_auth_environment, point_at, start)

BRANCH = "ccc-catalog-resync"
TOKEN_VARIABLE = "CATALOG_RESYNC_TOKEN"
LOCKFILE_COMMAND = ("pnpm", "install", "--lockfile-only", "--no-frozen-lockfile")
_IDENTITY = {
    "GIT_AUTHOR_NAME": "common-ci-configuration catalog re-sync",
    "GIT_AUTHOR_EMAIL": "ccc-catalog-resync@noreply.gitlab.syncad.com",
    "GIT_COMMITTER_NAME": "common-ci-configuration catalog re-sync",
    "GIT_COMMITTER_EMAIL": "ccc-catalog-resync@noreply.gitlab.syncad.com",
}
_TIMEOUT = 30
_PIPELINE_WAIT = 300
_MERGE_REFUSED = (401, 403)
_BRANCH_INDEX_WAITS = (1, 2, 4, 8)

_IN_SYNC = "already in sync"
_AUTO_MERGE = "re-synced and set to auto-merge"
_AWAITING = "re-synced awaiting a maintainer"
_ARCHIVED = "skipped: archived"


def _ccc_title(ccc_commit: str) -> str:
    return f"Re-sync ccc pnpm catalogs to common-ci-configuration@{ccc_commit[:8]}"


def resync(repo: Path, consumer: Consumer, ccc: Path, ccc_commit: str,
           lockfile_command: Sequence[str] = LOCKFILE_COMMAND) -> Optional[str]:
    """Commit, in the clone `repo` of `consumer`, its ccc submodule moved to `ccc_commit` of the
    ccc repository `ccc`, with (for a MERGE consumer) pnpm-workspace.yaml merged with that commit's
    catalogs and each pnpm-lock.yaml following them refreshed by `lockfile_command`.

    Returns the new commit's SHA, or None (committing nothing) when no file changed.
    Raises ConsumerError when `repo` has no such submodule (or, for a SYMLINK consumer, no
    pnpm-workspace.yaml symlinked into it), and subprocess.CalledProcessError when git, the
    merge or `lockfile_command` fails.
    """
    directories = point_at(repo, consumer, ccc, ccc_commit)
    for directory in directories:
        subprocess.run(list(lockfile_command), cwd=repo / directory, check=True)
    lockfiles = [posixpath.normpath(posixpath.join(directory, "pnpm-lock.yaml")) for directory in directories]
    files = ["pnpm-workspace.yaml", *lockfiles] if consumer.mode == MERGE else lockfiles
    if not git(repo, "status", "--porcelain", "--", *files, stdout=subprocess.PIPE):
        return None
    git(repo, "add", "--", *files)
    git(repo, "update-index", "--cacheinfo", f"160000,{ccc_commit},{consumer.submodule}")
    refreshed = f"refreshed {', '.join(lockfiles)} with `{' '.join(lockfile_command)}`."
    if consumer.mode == MERGE:
        body = f"Merged ccc's catalogs and overrides with {consumer.submodule}/{SYNC_SCRIPT} and {refreshed}"
    else:
        body = f"Moved {consumer.submodule} to the new catalogs and {refreshed}"
    message = f"{_ccc_title(ccc_commit)}\n\n{body}\n"
    subprocess.run(["git", "-C", str(repo), "commit", "--quiet", "-F", "-"], input=message, text=True, check=True,
                   env={**_IDENTITY, **os.environ})
    return git(repo, "rev-parse", "HEAD", stdout=subprocess.PIPE).strip()


class _HTTPError(ConsumerError):
    """An API call answered with HTTP status `code`."""

    def __init__(self, message: str, code: int) -> None:
        super().__init__(message)
        self.code = code


class _GitLab(NamedTuple):
    """The GitLab API at `api_url` (no trailing slash), called with `token`."""
    api_url: str
    token: str

    def call(self, method: str, path: str, data: Optional[Dict[str, Any]] = None) -> Any:
        """The decoded JSON response to `method` `path`; raises _HTTPError on an HTTP error, ConsumerError on a network error."""
        body = json.dumps(data).encode() if data is not None else None
        request = urllib.request.Request(f"{self.api_url}{path}", data=body, method=method, headers={
            "PRIVATE-TOKEN": self.token, "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=_TIMEOUT) as response:
                return json.load(response)
        except urllib.error.HTTPError as error:
            raise _HTTPError(f"{method} {path}: HTTP {error.code} {error.read().decode(errors='replace')[:500]}",
                             error.code) from error
        except urllib.error.URLError as error:
            raise ConsumerError(f"{method} {path}: {error.reason}") from error


def _open_merge_request(gitlab: _GitLab, project_id: int, target: str) -> Optional[Dict[str, Any]]:
    query = urllib.parse.urlencode({"state": "opened", "source_branch": BRANCH, "target_branch": target})
    found = gitlab.call("GET", f"/projects/{project_id}/merge_requests?{query}")
    return found[0] if found else None


def _create_merge_request(gitlab: _GitLab, project_id: int, fields: Dict[str, Any]) -> Dict[str, Any]:
    """Open the merge request `fields` describes from BRANCH. GitLab answers HTTP 400 "source_branch does not
    exist" until it has indexed a just-pushed branch, so that answer is retried after each of _BRANCH_INDEX_WAITS."""
    path = f"/projects/{project_id}/merge_requests"
    for wait in _BRANCH_INDEX_WAITS:
        try:
            return dict(gitlab.call("POST", path, fields))
        except _HTTPError as error:
            if error.code != 400 or "source_branch" not in str(error) or "does not exist" not in str(error):
                raise
            print(f"{error}; retrying in {wait}s", flush=True)
            time.sleep(wait)
    return dict(gitlab.call("POST", path, fields))


def _merge_when_pipeline_succeeds(gitlab: _GitLab, project_id: int, iid: int, sha: str) -> Optional[str]:
    """Set merge request `iid` to merge when its pipeline at `sha` succeeds; None once set, otherwise why it
    was not: the merge request has no pipeline at `sha` in time, or the token may not merge (HTTP 401/403).
    Raises ConsumerError for any other failure."""
    deadline = time.monotonic() + _PIPELINE_WAIT
    while True:
        request = gitlab.call("GET", f"/projects/{project_id}/merge_requests/{iid}")
        if (request.get("head_pipeline") or {}).get("sha") == sha:
            break
        if time.monotonic() > deadline:
            return f"no pipeline for {sha[:8]} after {_PIPELINE_WAIT}s"
        time.sleep(10)
    try:
        gitlab.call("PUT", f"/projects/{project_id}/merge_requests/{iid}/merge",
                    {"merge_when_pipeline_succeeds": True, "should_remove_source_branch": True, "sha": sha})
    except _HTTPError as error:
        if error.code not in _MERGE_REFUSED:
            raise
        return str(error)
    return None


def _description(consumer: Consumer, ccc_commit: str) -> str:
    server = os.environ.get("CI_PROJECT_URL", "https://gitlab.syncad.com/hive/common-ci-configuration")
    change = ("merges the catalogs into pnpm-workspace.yaml and refreshes pnpm-lock.yaml" if consumer.mode == MERGE
              else "refreshes each pnpm-lock.yaml next to a pnpm-workspace.yaml symlinked into it")
    merging = ("It is set to merge when its pipeline succeeds." if consumer.auto_merge
               else "This project is listed with `no-auto-merge`: it waits for a person to review and merge it.")
    return (f"common-ci-configuration's pnpm catalogs changed in {server}/-/commit/{ccc_commit}. This merge request, opened by its"
            f" `pnpm_catalog_resync` job, moves the `{consumer.submodule}` submodule there and {change}. {merging}"
            f" The next catalog change force-updates `{BRANCH}`.")


class _Outcome(NamedTuple):
    """A processed consumer: `state` is _IN_SYNC, _AUTO_MERGE, _AWAITING or _ARCHIVED; `message` says what was done."""
    state: str
    message: str


def _publish(gitlab: _GitLab, project: Dict[str, Any], consumer: Consumer, sha: str, ccc_commit: str) -> _Outcome:
    """Open or update the re-sync merge request of `sha`, already pushed to BRANCH, and set it to auto-merge
    unless the consumer is `no-auto-merge`. Its outcome names its URL, and when auto-merge is not set, why."""
    project_id, target = project["id"], project["default_branch"]
    fields = {"title": _ccc_title(ccc_commit), "description": _description(consumer, ccc_commit)}
    existing = _open_merge_request(gitlab, project_id, target)
    if existing:
        request = gitlab.call("PUT", f"/projects/{project_id}/merge_requests/{existing['iid']}", fields)
    else:
        request = _create_merge_request(gitlab, project_id, {**fields, "source_branch": BRANCH, "target_branch": target,
                                                             "remove_source_branch": True})
    url = str(request["web_url"])
    if not consumer.auto_merge:
        reason: Optional[str] = "the project is listed with no-auto-merge"
    else:
        reason = _merge_when_pipeline_succeeds(gitlab, project_id, request["iid"], sha)
    if reason is None:
        return _Outcome(_AUTO_MERGE, url)
    return _Outcome(_AWAITING, f"{url}; auto-merge not set: {reason}, a maintainer merges it")


def _pushed_with_tree(repo: Path, sha: str) -> Optional[str]:
    """The commit BRANCH has on `repo`'s origin when its tree is `sha`'s; None when it differs or there is no BRANCH."""
    if not git(repo, "ls-remote", "origin", f"refs/heads/{BRANCH}", stdout=subprocess.PIPE).strip():
        return None
    git(repo, "fetch", "--quiet", "--depth", "1", "origin", f"+refs/heads/{BRANCH}:refs/remotes/origin/{BRANCH}")
    pushed, tree = git(repo, "rev-parse", f"refs/remotes/origin/{BRANCH}", f"refs/remotes/origin/{BRANCH}^{{tree}}",
                       stdout=subprocess.PIPE).split()
    return pushed if tree == git(repo, "rev-parse", f"{sha}^{{tree}}", stdout=subprocess.PIPE).strip() else None


def _process(gitlab: _GitLab, consumer: Consumer, server_url: str, ccc_commit: str) -> _Outcome:
    project = gitlab.call("GET", f"/projects/{urllib.parse.quote(consumer.project, safe='')}")
    if project.get("archived"):
        return _Outcome(_ARCHIVED, "the project is archived, not re-synced; remove it from the consumer list")
    target = project["default_branch"]
    with tempfile.TemporaryDirectory(prefix="ccc-resync-") as work:
        repo = Path(work) / "repo"
        clone(server_url, consumer.project, repo, target)
        sha = resync(repo, consumer, ROOT, ccc_commit)
        if sha is None:
            stale = _open_merge_request(gitlab, project["id"], target)
            if stale:
                gitlab.call("PUT", f"/projects/{project['id']}/merge_requests/{stale['iid']}", {"state_event": "close"})
                return _Outcome(_IN_SYNC, f"in sync on {target}; closed the stale {stale['web_url']}")
            return _Outcome(_IN_SYNC, f"in sync on {target}")
        pushed = _pushed_with_tree(repo, sha)
        if pushed:
            published = _publish(gitlab, project, consumer, pushed, ccc_commit)
            return published._replace(message=f"{BRANCH} already carries this re-sync, not pushed; {published.message}")
        git(repo, "push", "--force", "origin", f"{sha}:refs/heads/{BRANCH}")
        return _publish(gitlab, project, consumer, sha, ccc_commit)


def _resync_all(gitlab: _GitLab, consumers: Sequence[Consumer], server_url: str, ccc_commit: str) -> int:
    """Re-sync each of `consumers` and print the summary; 1 when one got no up-to-date merge request, else 0."""
    states: Dict[str, List[str]] = {_AUTO_MERGE: [], _AWAITING: [], _IN_SYNC: [], _ARCHIVED: []}
    failed = []
    for consumer in consumers:
        print(f"== {consumer.project}", flush=True)
        try:
            outcome = _process(gitlab, consumer, server_url, ccc_commit)
        except (OSError, subprocess.CalledProcessError, ConsumerError) as error:
            print(f"{consumer.project}: FAILED: {error}", file=sys.stderr, flush=True)
            failed.append(consumer.project)
            continue
        print(f"{consumer.project}: {outcome.message}", flush=True)
        states[outcome.state].append(f"{consumer.project} ({outcome.message})" if outcome.state == _AWAITING
                                     else consumer.project)
    for state, projects in states.items():
        print(f"pnpm-catalog-resync: {state}: {', '.join(projects) or 'none'}")
    if failed:
        print(f"pnpm-catalog-resync: not re-synced: {', '.join(failed)}", file=sys.stderr)
        return 1
    return 0


def main() -> int:
    """Re-sync every listed consumer; return the exit status."""
    parser = argparse.ArgumentParser(description="Open a catalog re-sync merge request in every listed ccc catalog consumer.")
    parser.add_argument("--commit", default=os.environ.get("CI_COMMIT_SHA", "HEAD"),
                        help="ccc commit to move the consumers to (default: CI_COMMIT_SHA, else HEAD)")
    args = parser.parse_args()
    token = os.environ.get(TOKEN_VARIABLE, "")
    if not token:
        print(f"pnpm-catalog-resync: {TOKEN_VARIABLE} is not set, skipping: no consumer is re-synced. It needs a token with the"
              " api and write_repository scopes and the Developer role (merging is left to maintainers where only they may) on"
              f" the projects in {CONSUMERS.relative_to(ROOT)}, as a masked CI/CD variable of this project.")
        return 0
    try:
        consumers, ccc_commit = start(args.commit)
    except (OSError, subprocess.CalledProcessError, ConsumerError) as error:
        print(f"pnpm-catalog-resync: {error}: refusing to write lockfiles", file=sys.stderr)
        return 1
    server_url = os.environ.get("CI_SERVER_URL", "https://gitlab.syncad.com").rstrip("/")
    os.environ.update(git_auth_environment(server_url, token))
    gitlab = _GitLab(os.environ.get("CI_API_V4_URL", f"{server_url}/api/v4").rstrip("/"), token)
    return _resync_all(gitlab, consumers, server_url, ccc_commit)


if __name__ == "__main__":
    sys.exit(main())
