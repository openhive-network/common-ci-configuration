"""templates/python_projects.gitlab-ci.yml: how long .build_wheel_template keeps its artifacts.

GitLab accepts no variable in artifacts:expire_in, so the template takes the value
from one of two included files, selected by include:rules: one month on a protected
tag (a release, read by the PyPI publisher), one week anywhere else. Exactly one
of the two rules must hold for every ref.
"""

from pathlib import Path
from typing import Any, Dict, List

import pytest
import yaml

TEMPLATES = Path(__file__).resolve().parent.parent / "templates"
_Loader: Any = type("_Loader", (yaml.SafeLoader,), {})
_Loader.add_constructor("!reference", lambda loader, node: loader.construct_sequence(node))


def _load(name: str) -> Dict[str, Any]:
    return yaml.load((TEMPLATES / name).read_text(), Loader=_Loader)


def _expiry_includes() -> List[Dict[str, Any]]:
    return [entry for entry in _load("python_projects.gitlab-ci.yml")["include"] if "python_wheel_artifacts" in entry["local"]]


def test_the_template_itself_sets_no_expiry_so_the_included_file_decides() -> None:
    # the including file overrides what it includes: a value here would defeat both files
    assert "expire_in" not in _load("python_projects.gitlab-ci.yml")[".build_wheel_template"]["artifacts"]


@pytest.mark.parametrize("name, expected", [
    ("python_wheel_artifacts_release.gitlab-ci.yml", "1 month"),
    ("python_wheel_artifacts_default.gitlab-ci.yml", "1 week"),
])
def test_each_file_sets_only_the_expiry_of_the_wheel_build_template(name: str, expected: str) -> None:
    assert _load(name) == {".build_wheel_template": {"artifacts": {"expire_in": expected}}}


def test_exactly_one_file_is_included_for_every_ref() -> None:
    rules = {Path(entry["local"]).name: [rule["if"] for rule in entry["rules"]] for entry in _expiry_includes()}
    assert rules == {
        "python_wheel_artifacts_release.gitlab-ci.yml": ['$CI_COMMIT_TAG && $CI_COMMIT_REF_PROTECTED == "true"'],
        "python_wheel_artifacts_default.gitlab-ci.yml": ['$CI_COMMIT_TAG == null || $CI_COMMIT_REF_PROTECTED != "true"'],
    }
    assert all((TEMPLATES.parent / entry["local"]).is_file() for entry in _expiry_includes())
