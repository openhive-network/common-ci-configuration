#!/usr/bin/env python3
"""Check that a project's CI config routes every job by runner trust.

Jobs of protected refs may run only on the `trusted` runners, all others only on
`untrusted` ones (docs/runner-trust.md). That holds when the project's
workflow:rules set RUNNER_TRUST from the ref's protection and every job's tags
include $RUNNER_TRUST. This script asks GitLab's ci/lint API for the project's
merged config at a ref (includes, extends and !reference resolved) and reports:

  - every job whose effective tags lack $RUNNER_TRUST (trigger jobs, which run on
    no runner, and hs-denser deployment jobs are exempt);
  - every job that sets RUNNER_TRUST itself (job variables override the workflow's);
  - a global RUNNER_TRUST other than "trusted";
  - workflow:rules that never set RUNNER_TRUST, a rule that starts a pipeline
    without setting it, and a rule setting it to anything but "trusted" whose
    condition does not require an unprotected ref.

  check-runner-trust.py <project path> <ref>
  check-runner-trust.py --merged-yaml FILE

The API is asked with GITLAB_TOKEN (a token that can read the project's CI
config) at CI_SERVER_URL (default https://gitlab.syncad.com). --merged-yaml
checks a merged config saved from the API instead.

Exit status: 0 when nothing is found, 1 on any finding, 2 when the config could
not be read or GitLab reports it invalid.
"""

import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Dict, List, Optional

import yaml

TRUST_TAG = "$RUNNER_TRUST"
TRUST_VARIABLE = "RUNNER_TRUST"
EXEMPT_TAG = "hs-denser"
DEFAULT_SERVER = "https://gitlab.syncad.com"
TIMEOUT = 60
# Top-level keys of a CI config that are not jobs
GLOBAL_KEYWORDS = {
    "after_script", "before_script", "cache", "default", "image", "include",
    "services", "spec", "stages", "types", "variables", "workflow",
}
_UNPROTECTED_CONDITION = re.compile(r"""\$\{?CI_COMMIT_REF_PROTECTED\}?\s*!=\s*["']true["']""")


class ConfigError(Exception):
    """The merged config could not be fetched or is not a valid CI config."""


def fetch_merged_config(server: str, token: str, project: str, ref: str) -> Dict[str, Any]:
    """The merged CI config of `project` at `ref`, from GitLab's ci/lint API."""
    query = urllib.parse.urlencode({"content_ref": ref, "include_merged_yaml": "true"})
    url = f"{server.rstrip('/')}/api/v4/projects/{urllib.parse.quote(project, safe='')}/ci/lint?{query}"
    request = urllib.request.Request(url, headers={"PRIVATE-TOKEN": token})
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT) as response:
            result = json.load(response)
    except urllib.error.HTTPError as error:
        raise ConfigError(f"{url}: HTTP {error.code} {error.reason}") from error
    except (urllib.error.URLError, json.JSONDecodeError) as error:
        raise ConfigError(f"{url}: {error}") from error
    if not result.get("valid"):
        raise ConfigError(f"{project}@{ref}: GitLab reports the config invalid: {result.get('errors')}")
    return parse_merged_yaml(result.get("merged_yaml") or "")


def parse_merged_yaml(text: str) -> Dict[str, Any]:
    """The config mapping of a merged_yaml document."""
    try:
        config = yaml.safe_load(text)
    except yaml.YAMLError as error:
        raise ConfigError(f"merged config is not YAML: {error}") from error
    if not isinstance(config, dict):
        raise ConfigError("merged config is not a mapping")
    return config


def _flatten(items: Any) -> List[Any]:
    """`items` with nested lists (left by !reference) flattened, as GitLab does."""
    if not isinstance(items, list):
        return [items]
    return [leaf for item in items for leaf in _flatten(item)]


def _variable_value(variables: Any) -> Optional[str]:
    """RUNNER_TRUST's value in a variables: mapping, None when it is not set there."""
    if not isinstance(variables, dict) or TRUST_VARIABLE not in variables:
        return None
    value = variables[TRUST_VARIABLE]
    if isinstance(value, dict):
        value = value.get("value")
    return "" if value is None else str(value)


def _inherits_default_tags(job: Dict[str, Any]) -> bool:
    inherit = job.get("inherit", {})
    default = inherit.get("default", True) if isinstance(inherit, dict) else True
    return "tags" in default if isinstance(default, list) else bool(default)


def _effective_tags(job: Dict[str, Any], default: Dict[str, Any]) -> List[str]:
    if "tags" in job:
        tags = job["tags"]
    elif _inherits_default_tags(job):
        tags = default.get("tags")
    else:
        tags = None
    return [str(tag) for tag in _flatten(tags or [])]


def job_findings(config: Dict[str, Any]) -> List[str]:
    """Findings about the jobs of a merged config."""
    configured_default = config.get("default")
    default: Dict[str, Any] = configured_default if isinstance(configured_default, dict) else {}
    findings = []
    for name, job in config.items():
        if name in GLOBAL_KEYWORDS or name.startswith(".") or not isinstance(job, dict) or "trigger" in job:
            continue
        tags = _effective_tags(job, default)
        if EXEMPT_TAG in tags:
            continue
        if TRUST_TAG not in tags:
            findings.append(f"job {name}: tags {tags} lack {TRUST_TAG}")
        if _variable_value(job.get("variables")) is not None:
            findings.append(f"job {name}: sets {TRUST_VARIABLE} in its variables, overriding the workflow's")
    return findings


def workflow_findings(config: Dict[str, Any]) -> List[str]:
    """Findings about the global RUNNER_TRUST and the workflow:rules of a merged config."""
    findings = []
    global_value = _variable_value(config.get("variables"))
    if global_value not in (None, "trusted"):
        findings.append(f'variables: global {TRUST_VARIABLE} is "{global_value}", not "trusted"')
    workflow = config.get("workflow")
    rules = [rule for rule in _flatten(workflow.get("rules", []) if isinstance(workflow, dict) else []) if isinstance(rule, dict)]
    if not any(_variable_value(rule.get("variables")) is not None for rule in rules):
        findings.append(f"workflow: no rule sets {TRUST_VARIABLE} (add .runner_trust_rules last in workflow:rules)")
        return findings
    for number, rule in enumerate(rules, start=1):
        if rule.get("when") == "never":
            continue
        condition = str(rule.get("if", ""))
        value = _variable_value(rule.get("variables"))
        label = f"workflow rule {number} (if: {condition or '<always>'})"
        if value is None:
            findings.append(f"{label}: starts a pipeline without setting {TRUST_VARIABLE}")
        elif value != "trusted" and ("||" in condition or not _UNPROTECTED_CONDITION.search(condition)):
            findings.append(f'{label}: sets {TRUST_VARIABLE}="{value}" without requiring $CI_COMMIT_REF_PROTECTED != "true"')
    return findings


def main() -> int:
    """Read the config, print the findings and return the exit status."""
    parser = argparse.ArgumentParser(description="Check that a project's CI config routes every job by runner trust.")
    parser.add_argument("project", nargs="?", help="project path, e.g. hive/balance_tracker")
    parser.add_argument("ref", nargs="?", help="branch, tag or commit whose config is checked")
    parser.add_argument("--merged-yaml", metavar="FILE", help="check this saved merged config instead of asking GitLab")
    args = parser.parse_args()
    try:
        if args.merged_yaml:
            with open(args.merged_yaml, encoding="utf-8") as merged:
                config = parse_merged_yaml(merged.read())
            source = args.merged_yaml
        else:
            if not args.project or not args.ref:
                parser.error("give a project path and a ref, or --merged-yaml FILE")
            token = os.environ.get("GITLAB_TOKEN", "")
            if not token:
                parser.error("GITLAB_TOKEN is not set")
            config = fetch_merged_config(os.environ.get("CI_SERVER_URL", DEFAULT_SERVER), token, args.project, args.ref)
            source = f"{args.project}@{args.ref}"
    except (ConfigError, OSError) as error:
        print(f"ERROR: {error}")
        return 2
    findings = workflow_findings(config) + job_findings(config)
    for finding in findings:
        print(finding)
    print(f"{source}: {len(findings)} finding(s)" if findings else f"{source}: every job is routed by runner trust")
    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
