#!/bin/bash
#
# pypi-publish.sh - Publish the Python packages of pypi-publish/packages.json to PyPI
#
# The whole publication in one call: installs the uv pinned in
# pypi-publish/requirements.txt, then runs scripts/python/pypi-publish.py, which
# checks the release and uploads its files. How to use it: pypi-publish/README.md;
# reference: docs/pypi-publishing.md.
#
# Usage:
#   scripts/bash/pypi-publish.sh
#       In the publish_pypi job. The release is the tag of the pipeline.
#   scripts/bash/pypi-publish.sh <release>
#       Outside a job, in the python-test-tools image, from a checkout of this
#       repository at tag <release>.
#
# Environment:
#   PUBLISH_PYPI_TOKEN  a one-time PyPI API token. Without it this is a trial run:
#                       every check, the plan, no upload.
#   GITLAB_TOKEN        outside a job: a personal access token with read_api, which
#                       reads the projects' tags, pipelines and artifacts.
#   CI_API_V4_URL,      outside a job: GitLab's API and this repository's path
#   CI_PROJECT_PATH     there, when they are not gitlab.syncad.com and
#                       hive/common-ci-configuration.
#
# Exit codes:
#   0 - the trial run or the publication succeeded
#   1 - a check or an upload failed, or the call was wrong
#

set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"

fail() {
  echo "ERROR: $*" >&2
  exit 1
}

cd "${ROOT}"

if [[ -n "${CI_JOB_TOKEN:-}" ]]; then
  [[ $# -eq 0 ]] || fail "in a job the release is the tag of the pipeline: call this script without arguments"
else
  [[ $# -eq 1 && -n "$1" ]] || fail "usage: $0 <release>   (outside a job the release is named, for example 1.28.10)"
  [[ -n "${GITLAB_TOKEN:-}" ]] || fail "GITLAB_TOKEN is not set: outside a job a personal access token with read_api reads GitLab"
  # What GitLab sets in a job, taken from the call and the checkout. The Python
  # script publishes only when this commit is the one the protected tag names.
  export CI_COMMIT_TAG="$1"
  export CI_API_V4_URL="${CI_API_V4_URL:-https://gitlab.syncad.com/api/v4}"
  export CI_PROJECT_PATH="${CI_PROJECT_PATH:-hive/common-ci-configuration}"
  CI_COMMIT_SHA="$(git rev-parse HEAD)"
  export CI_COMMIT_SHA
  if [[ -n "${PUBLISH_PYPI_TOKEN:-}" && -n "$(git status --porcelain --untracked-files=no)" ]]; then
    fail "the checkout has uncommitted changes: publish from the unchanged commit of tag $1"
  fi
fi

# uv uploads the files (uv publish); the requirements file pins it by sha256
pip install --quiet --disable-pip-version-check --require-hashes --only-binary=:all: \
  --requirement=pypi-publish/requirements.txt

exec python3 scripts/python/pypi-publish.py
