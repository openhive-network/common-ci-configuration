"""Runner trust routing: every job runs on the runner pool its ref's protection allows.

The templates and this project's own config are checked statically: every
template tags: list includes $RUNNER_TRUST, and scripts/python/check-runner-trust.py
reports nothing for this repository's merged config (local includes, extends and
!reference resolved here as GitLab does). The checker itself is run on configs
that leak a protected job onto untrusted runners or leave a job unrouted.
"""

import copy
import importlib.util
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any, Dict, List

import pytest
import yaml

ROOT = Path(__file__).resolve().parent.parent
TEMPLATES = ROOT / "templates"
SCRIPT = ROOT / "scripts" / "python" / "check-runner-trust.py"


class _Reference(List[Any]):
    """A GitLab `!reference [key, ...]` path."""


_Loader: Any = type("_Loader", (yaml.SafeLoader,), {})
_Loader.add_constructor("!reference", lambda loader, node: _Reference(loader.construct_sequence(node)))


def _load_module(name: str, path: Path) -> ModuleType:
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


check = _load_module("check_runner_trust", SCRIPT)


def _load(path: Path) -> Dict[str, Any]:
    return yaml.load(path.read_text(), Loader=_Loader) or {}


def _local_includes(config: Dict[str, Any]) -> List[Path]:
    includes = config.get("include", [])
    entries = includes if isinstance(includes, list) else [includes]
    return [ROOT / entry["local"].lstrip("/") for entry in entries if isinstance(entry, dict) and "local" in entry]


def _deep_merge(base: Dict[str, Any], override: Dict[str, Any]) -> Dict[str, Any]:
    merged = copy.deepcopy(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _merge_includes(path: Path, seen: List[Path]) -> Dict[str, Any]:
    """`path`'s config over its local includes', depth first, each file once."""
    seen.append(path)
    config = _load(path)
    merged: Dict[str, Any] = {}
    for include in _local_includes(config):
        if include not in seen:
            merged = _deep_merge(merged, _merge_includes(include, seen))
    config.pop("include", None)
    return _deep_merge(merged, config)


def _extended(config: Dict[str, Any], name: str) -> Dict[str, Any]:
    job = config[name]
    parents = job.get("extends", [])
    resolved: Dict[str, Any] = {}
    for parent in [parents] if isinstance(parents, str) else parents:
        resolved = _deep_merge(resolved, _extended(config, parent))
    resolved = _deep_merge(resolved, job)
    resolved.pop("extends", None)
    return resolved


def _dereference(config: Dict[str, Any], value: Any) -> Any:
    if isinstance(value, _Reference):
        target: Any = config
        for part in value:
            target = target[part]
        return _dereference(config, target)
    if isinstance(value, list):
        return [_dereference(config, item) for item in value]
    if isinstance(value, dict):
        return {key: _dereference(config, item) for key, item in value.items()}
    return value


def _merged_config(path: Path) -> Dict[str, Any]:
    """The merged config GitLab's ci/lint would give for `path` (local includes only)."""
    config = _merge_includes(path, [])
    extended = {
        name: _extended(config, name) if isinstance(value, dict) and name not in check.GLOBAL_KEYWORDS else value
        for name, value in config.items()
    }
    merged: Dict[str, Any] = _dereference(extended, extended)
    return merged


def _template_tag_lists() -> List[Any]:
    return [
        pytest.param(path, name, value["tags"], id=f"{path.name}:{name}")
        for path in sorted(TEMPLATES.glob("*.yml"))
        for name, value in _load(path).items()
        if isinstance(value, dict) and "tags" in value
    ]


@pytest.mark.parametrize("path, name, tags", _template_tag_lists())
def test_template_tags_include_runner_trust(path: Path, name: str, tags: List[str]) -> None:
    if check.EXEMPT_TAG in tags:
        assert check.TRUST_TAG not in tags, f"{path.name}: {name} runs on {check.EXEMPT_TAG}, outside the trust pools"
        return
    assert check.TRUST_TAG in tags, f"{path.name}: {name}'s tags {tags} lack {check.TRUST_TAG}"


def test_job_defaults_route_by_runner_trust() -> None:
    assert check.TRUST_TAG in _load(TEMPLATES / "base.gitlab-ci.yml")[".job-defaults"]["tags"]


@pytest.mark.parametrize("path", sorted(TEMPLATES.glob("*.yml")), ids=lambda path: path.name)
def test_templates_with_trust_tags_default_to_untrusted(path: Path) -> None:
    merged = _merge_includes(path, [])
    routed = [name for name, value in _load(path).items() if isinstance(value, dict) and check.TRUST_TAG in value.get("tags", [])]
    if routed:
        assert merged.get("variables", {}).get(check.TRUST_VARIABLE) == "untrusted", (
            f"{path.name} routes {routed} by {check.TRUST_TAG} but neither it nor its local includes default it to untrusted"
        )
    for name, value in _load(path).items():
        if isinstance(value, dict) and name not in check.GLOBAL_KEYWORDS:
            assert check.TRUST_VARIABLE not in (value.get("variables") or {}), f"{path.name}: {name} overrides {check.TRUST_VARIABLE}"


def test_runner_trust_rules_route_by_ref_protection() -> None:
    config = {"workflow": {"rules": [_load(TEMPLATES / "base.gitlab-ci.yml")[".runner_trust_rules"]["rules"]]}}

    assert not check.workflow_findings(config)


def test_this_project_routes_every_job_by_runner_trust() -> None:
    config = _merged_config(ROOT / ".gitlab-ci.yml")

    assert check.workflow_findings(config) + check.job_findings(config) == []


def _run(tmp_path: Path, config: Dict[str, Any]) -> "subprocess.CompletedProcess[str]":
    merged = tmp_path / "merged.yml"
    merged.write_text(yaml.safe_dump(config, sort_keys=False))
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--merged-yaml", str(merged)], capture_output=True, text=True, check=False
    )


ADOPTED = {
    "variables": {"RUNNER_TRUST": "untrusted"},
    "workflow": {
        "rules": [
            {"if": "$CI_PIPELINE_SOURCE == \"merge_request_event\"", "when": "never"},
            [
                {"if": '$CI_COMMIT_REF_PROTECTED == "true"', "variables": {"RUNNER_TRUST": "trusted"}},
                {"if": '$CI_COMMIT_REF_PROTECTED != "true"', "variables": {"RUNNER_TRUST": "untrusted"}},
            ],
        ]
    },
    "default": {"tags": ["public-runner-docker", "$RUNNER_TRUST"]},
    "build": {"script": ["make"]},
    "sync": {"script": ["sync"], "tags": ["data-cache-storage", "$RUNNER_TRUST"]},
    "deploy": {"script": ["deploy"], "tags": ["hs-denser"]},
    "downstream": {"trigger": {"project": "hive/haf"}},
    ".hidden": {"script": ["x"], "tags": ["public-runner-docker"]},
}


def test_adopted_config_has_no_finding(tmp_path: Path) -> None:
    result = _run(tmp_path, ADOPTED)

    assert result.returncode == 0, result.stdout
    assert "every job is routed by runner trust" in result.stdout


def test_workflow_without_rule_block_relies_on_the_default(tmp_path: Path) -> None:
    config: Dict[str, Any] = copy.deepcopy(ADOPTED)
    config["workflow"]["rules"] = [{"if": "$CI_COMMIT_BRANCH"}, {"if": "$CI_COMMIT_TAG"}]

    result = _run(tmp_path, config)

    assert result.returncode == 0, result.stdout


def test_unadopted_config_names_untagged_jobs(tmp_path: Path) -> None:
    config = {
        "variables": {"RUNNER_TRUST": "untrusted"},
        "workflow": {"rules": [{"if": "$CI_COMMIT_BRANCH"}]},
        "sync": {"script": ["sync"], "tags": ["data-cache-storage", "fast"]},
        "lint": {"script": ["lint"]},
        "deploy": {"script": ["deploy"], "tags": ["hs-denser"]},
    }

    result = _run(tmp_path, config)

    assert result.returncode == 1
    findings = result.stdout.splitlines()[:-1]
    assert findings == [
        "job sync: tags ['data-cache-storage', 'fast'] lack $RUNNER_TRUST",
        "job lint: tags [] lack $RUNNER_TRUST",
    ]


@pytest.mark.parametrize(
    "change, finding",
    [
        pytest.param(
            lambda c: c["workflow"]["rules"].insert(1, {"variables": {"RUNNER_TRUST": "untrusted"}}),
            'workflow rule 2 (if: <always>): sets RUNNER_TRUST="untrusted" without requiring $CI_COMMIT_REF_PROTECTED != "true"',
            id="untrusted-on-any-ref",
        ),
        pytest.param(
            lambda c: c["workflow"]["rules"].insert(
                1, {"if": '$CI_COMMIT_TAG || $CI_COMMIT_REF_PROTECTED != "true"', "variables": {"RUNNER_TRUST": "untrusted"}}
            ),
            'workflow rule 2 (if: $CI_COMMIT_TAG || $CI_COMMIT_REF_PROTECTED != "true"): sets RUNNER_TRUST="untrusted" '
            'without requiring $CI_COMMIT_REF_PROTECTED != "true"',
            id="untrusted-or-condition",
        ),
        pytest.param(
            lambda c: c["variables"].update(RUNNER_TRUST=""),
            'variables: global RUNNER_TRUST is "", not "untrusted"',
            id="empty-global-default",
        ),
        pytest.param(
            lambda c: c["variables"].update(RUNNER_TRUST="trusted"),
            'variables: global RUNNER_TRUST is "trusted", not "untrusted"',
            id="trusted-global-default",
        ),
        pytest.param(
            lambda c: c["build"].update(variables={"RUNNER_TRUST": "untrusted"}),
            "job build: sets RUNNER_TRUST in its variables, overriding the workflow's",
            id="job-overrides-variable",
        ),
        pytest.param(
            lambda c: c["build"].update(inherit={"default": ["image"]}),
            "job build: tags [] lack $RUNNER_TRUST",
            id="job-not-inheriting-default-tags",
        ),
    ],
)
def test_config_leaking_or_unrouted_is_reported(tmp_path: Path, change: Any, finding: str) -> None:
    config = copy.deepcopy(ADOPTED)
    change(config)

    result = _run(tmp_path, config)

    assert result.returncode == 1
    assert result.stdout.splitlines()[:-1] == [finding]


def test_unreadable_config_exits_2(tmp_path: Path) -> None:
    merged = tmp_path / "merged.yml"
    merged.write_text("- not\n- a mapping\n")

    result = subprocess.run([sys.executable, str(SCRIPT), "--merged-yaml", str(merged)], capture_output=True, text=True, check=False)

    assert result.returncode == 2
    assert result.stdout.startswith("ERROR: merged config is not a mapping")
