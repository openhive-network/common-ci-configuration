"""Release documentation on GitLab Pages instead of the project wiki.

.npm_release_docs_pages_template runs in tag pipelines only. Its script is run
as GitLab would (entries joined under `set -eo pipefail`) in a git repository
with tags, against a stand-in curl that answers the artifact download of each
earlier tag from fixture files. The deprecated .npm_push_doc_template alias and
npm_set_doc_url.sh are run the same way.
"""

import os
import shutil
import subprocess
import urllib.parse
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Optional

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
TEMPLATE = ROOT / "templates" / "npm_projects.gitlab-ci.yml"
SET_DOC_URL = ROOT / "scripts" / "bash" / "npm-helpers" / "npm_set_doc_url.sh"
PAGES_JOB = "release_docs"
PAGES_URL = "https://wax-cb93b7.pages.syncad.com"

STUB_CURL = """#!/usr/bin/env python3
import os, shutil, sys, urllib.parse
from pathlib import Path
args = sys.argv[1:]
output = args[args.index("--output") + 1]
url = urllib.parse.urlsplit(args[-1])
with open(os.environ["CURL_LOG"], "a", encoding="utf-8") as log:
    log.write(args[-1] + "\\n")
ref = urllib.parse.unquote(url.path.split("/jobs/artifacts/")[1].split("/download")[0])
assert urllib.parse.parse_qs(url.query)["job"] == [os.environ["CI_JOB_NAME"]]
fixtures = Path(os.environ["ARTIFACTS"])
encoded = urllib.parse.quote(ref, safe="")
if (fixtures / (encoded + ".status")).exists():
    print((fixtures / (encoded + ".status")).read_text().strip(), end="")
elif (fixtures / (encoded + ".zip")).exists():
    shutil.copy(fixtures / (encoded + ".zip"), output)
    print("200", end="")
else:
    print("404", end="")
"""


class _Reference(List[Any]):
    """A GitLab `!reference [key, ...]` path."""


_Loader: Any = type("_Loader", (yaml.SafeLoader,), {})
_Loader.add_constructor("!reference", lambda loader, node: _Reference(loader.construct_sequence(node)))


def _template() -> Dict[str, Any]:
    template: Dict[str, Any] = yaml.load(TEMPLATE.read_text(), Loader=_Loader)
    return template


def _run_script(job: str, cwd: Path, env: Dict[str, str]) -> subprocess.CompletedProcess[str]:
    script = "set -eo pipefail\n" + "\n".join(_template()[job]["script"])
    return subprocess.run(["bash", "-c", script], cwd=cwd, env={**os.environ, **env}, capture_output=True, text=True, check=False)


def _git(repo: Path, *args: str) -> None:
    subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True, capture_output=True)


def _write_artifact(path: Path, files: Dict[str, str]) -> None:
    with zipfile.ZipFile(path, "w") as archive:
        for name, content in files.items():
            archive.writestr(f"public/{name}", content)


def _publish(tmp_path: Path, tags: List[str], artifacts: Dict[str, Optional[Dict[str, str]]],
             statuses: Optional[Dict[str, str]] = None) -> subprocess.CompletedProcess[str]:
    """Runs the pages job for the last of `tags` (created in order) in tmp_path/repo."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-q")
    for number, tag in enumerate(tags):
        _git(repo, "commit", "-q", "--allow-empty", "-m", tag, "--date", f"2026-01-{number + 1:02d}T00:00:00")
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=t", "-c", "user.email=t@t", "tag", "-a", tag, "-m", tag],
                       check=True, capture_output=True,
                       env={**os.environ, "GIT_COMMITTER_DATE": f"2026-01-{number + 1:02d}T00:00:00"})
    fixtures = tmp_path / "artifacts"
    fixtures.mkdir()
    for tag, files in artifacts.items():
        if files is not None:
            _write_artifact(fixtures / (urllib.parse.quote(tag, safe="") + ".zip"), files)
    for tag, status in (statuses or {}).items():
        (fixtures / (urllib.parse.quote(tag, safe="") + ".status")).write_text(status)
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "curl").write_text(STUB_CURL)
    (tools / "curl").chmod(0o755)
    docs = repo / "docs-output" / "ts"
    docs.mkdir(parents=True)
    (docs / "index.html").write_text(f"docs of {tags[-1]}")
    (tmp_path / "curl.log").touch()
    return _run_script(".npm_release_docs_pages_template", repo, {
        "PATH": f"{tools}:{os.environ['PATH']}",
        "ARTIFACTS": str(fixtures),
        "CURL_LOG": str(tmp_path / "curl.log"),
        "CI_COMMIT_TAG": tags[-1],
        "CI_JOB_NAME": PAGES_JOB,
        "CI_JOB_TOKEN": "job-token",
        "CI_API_V4_URL": "https://gitlab.example/api/v4",
        "CI_PROJECT_ID": "42",
        "CI_PROJECT_TITLE": "wax",
        "CI_PAGES_URL": PAGES_URL,
        "RELEASE_DOCS_DIR": str(docs),
    })


def test_release_docs_run_in_tag_pipelines_only() -> None:
    job = _template()[".npm_release_docs_pages_template"]
    assert job["rules"] == [{"if": "$CI_COMMIT_TAG"}]
    assert job["pages"] is True
    assert job["extends"] == ".job-defaults"


def test_no_template_or_script_references_the_wiki_token() -> None:
    files = [*(ROOT / "templates").glob("*.yml"), *(ROOT / "scripts").rglob("*.sh")]
    assert [str(path) for path in files if "WIKI_PUSH_TOKEN" in path.read_text()] == []
    assert not (ROOT / "scripts" / "bash" / "npm-helpers" / "npm_push_doc.sh").exists()


def test_release_keeps_earlier_releases_and_lists_them(tmp_path: Path) -> None:
    result = _publish(tmp_path, ["1.0.0", "1.1.0", "1.2.0"], {
        "1.1.0": {"1.0.0/index.html": "docs of 1.0.0", "1.1.0/index.html": "docs of 1.1.0",
                  "versions.txt": "1.1.0\n1.0.0\n", "index.html": "old index"},
        "1.0.0": {"1.0.0/index.html": "stale"},
    })
    assert result.returncode == 0, result.stderr
    public = tmp_path / "repo" / "public"
    assert (public / "1.2.0" / "index.html").read_text() == "docs of 1.2.0"
    assert (public / "1.1.0" / "index.html").read_text() == "docs of 1.1.0"
    assert (public / "1.0.0" / "index.html").read_text() == "docs of 1.0.0"
    assert (public / "versions.txt").read_text().splitlines() == ["1.2.0", "1.1.0", "1.0.0"]
    index = (public / "index.html").read_text()
    assert index.index('href="1.2.0/"') < index.index('href="1.1.0/"') < index.index('href="1.0.0/"')
    assert (tmp_path / "repo" / "gen_doc.env").read_text().strip() == f"GEN_DOC_URL={PAGES_URL}/1.2.0/"
    # the newest earlier tag with an artifact is the only one restored
    assert len((tmp_path / "curl.log").read_text().splitlines()) == 1


def test_tags_without_the_job_are_skipped_and_first_release_starts_the_site(tmp_path: Path) -> None:
    result = _publish(tmp_path, ["0.9.0", "1.0.0"], {})
    assert result.returncode == 0, result.stderr
    public = tmp_path / "repo" / "public"
    assert sorted(path.name for path in public.iterdir()) == ["1.0.0", "index.html", "versions.txt"]
    assert (public / "versions.txt").read_text().splitlines() == ["1.0.0"]
    assert "/jobs/artifacts/0.9.0/download?job=release_docs" in (tmp_path / "curl.log").read_text()


def test_failed_restore_fails_instead_of_dropping_earlier_releases(tmp_path: Path) -> None:
    result = _publish(tmp_path, ["1.0.0", "1.1.0"], {"1.0.0": {"1.0.0/index.html": "x"}}, statuses={"1.0.0": "500"})
    assert result.returncode != 0
    assert "HTTP 500" in result.stderr
    assert not (tmp_path / "repo" / "public" / "1.1.0").exists()


def test_rerun_of_a_tag_replaces_its_docs_and_lists_it_once(tmp_path: Path) -> None:
    result = _publish(tmp_path, ["1.0.0", "1.1.0"], {
        "1.0.0": {"1.0.0/index.html": "docs of 1.0.0", "1.1.0/index.html": "old", "1.1.0/gone.html": "old",
                  "versions.txt": "1.1.0\n1.0.0\n"},
    })
    assert result.returncode == 0, result.stderr
    public = tmp_path / "repo" / "public"
    assert not (public / "1.1.0" / "gone.html").exists()
    assert (public / "versions.txt").read_text().splitlines() == ["1.1.0", "1.0.0"]


def test_tag_names_are_escaped_in_the_index(tmp_path: Path) -> None:
    result = _publish(tmp_path, ["v1&<b>"], {})
    assert result.returncode == 0, result.stderr
    index = (tmp_path / "repo" / "public" / "index.html").read_text()
    assert "<b>" not in index
    assert 'href="v1%26%3Cb%3E/"' in index


@pytest.mark.parametrize("has_docs, succeeds", [(True, True), (False, False)])
def test_deprecated_alias_only_keeps_the_docs_artifact(tmp_path: Path, has_docs: bool, succeeds: bool) -> None:
    job = _template()[".npm_push_doc_template"]
    assert job["artifacts"]["paths"] == ["${DIST_DIR}/docs"]
    assert "rules" not in job
    if has_docs:
        (tmp_path / "dist" / "docs").mkdir(parents=True)
    tools = tmp_path / "tools"
    tools.mkdir()
    for command in ("git", "curl"):
        (tools / command).write_text("#!/bin/sh\necho \"$0 must not run\" >&2\nexit 99\n")
        (tools / command).chmod(0o755)
    result = _run_script(".npm_push_doc_template", tmp_path,
                         {"DIST_DIR": str(tmp_path / "dist"), "PATH": f"{tools}:{os.environ['PATH']}"})
    assert (result.returncode == 0) is succeeds, result.stderr
    assert "must not run" not in result.stderr


def _set_doc_url(tmp_path: Path, *extra_args: str,
                 env: Optional[Dict[str, str]] = None) -> subprocess.CompletedProcess[str]:
    project = tmp_path / "project"
    project.mkdir()
    (project / "README.md").write_text("Docs: ${GEN_DOC_URL}\n")
    shutil.copy(SET_DOC_URL, tmp_path / SET_DOC_URL.name)
    ci_env = {k: v for k, v in os.environ.items() if not k.startswith("CI_")}
    return subprocess.run(["bash", str(tmp_path / SET_DOC_URL.name), str(project), "https://gitlab.example/hive/wax", "develop",
                           "true", "GEN_DOC_URL", str(project / "README.md"), *extra_args],
                          cwd=tmp_path, env={**ci_env, **(env or {})}, check=False, capture_output=True, text=True)


@pytest.mark.parametrize("tag, url", [("1.2.0", f"{PAGES_URL}/1.2.0/"), ("", f"{PAGES_URL}/")])
def test_readme_links_to_pages_docs(tmp_path: Path, tag: str, url: str) -> None:
    # The job's own variables must not override the URL and tag the template passes
    result = _set_doc_url(tmp_path, PAGES_URL + "/", tag,
                          env={"CI_PAGES_URL": "https://other.pages.example/", "CI_COMMIT_TAG": "9.9.9"})
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "project" / "README.md").read_text() == f"Docs: {url}\n"
    assert (tmp_path / "gen_doc.env").read_text() == f"GEN_DOC_URL={url}\n"


@pytest.mark.parametrize("env, url", [
    ({"CI_PAGES_URL": "https://x.pages.example/", "CI_COMMIT_TAG": "v1"}, "https://x.pages.example/v1/"),
    ({"CI_PAGES_URL": "https://x.pages.example/"}, "https://x.pages.example/"),
])
def test_six_argument_callers_get_the_url_from_ci_variables(tmp_path: Path, env: Dict[str, str], url: str) -> None:
    result = _set_doc_url(tmp_path, env=env)
    assert result.returncode == 0, result.stderr
    assert (tmp_path / "project" / "README.md").read_text() == f"Docs: {url}\n"
    assert (tmp_path / "gen_doc.env").read_text() == f"GEN_DOC_URL={url}\n"


def test_missing_pages_url_fails_naming_both_sources(tmp_path: Path) -> None:
    result = _set_doc_url(tmp_path)
    assert result.returncode != 0
    assert "arg #7" in result.stderr and "CI_PAGES_URL" in result.stderr
    assert (tmp_path / "project" / "README.md").read_text() == "Docs: ${GEN_DOC_URL}\n"


def test_build_template_passes_pages_url_and_tag() -> None:
    template = _template()[".npm_build_template"]
    assert template["variables"]["DOC_PAGES_URL"] == "${CI_PAGES_URL}"
    assert '"${DOC_PAGES_URL}" "${CI_COMMIT_TAG}"' in template["script"][0]
