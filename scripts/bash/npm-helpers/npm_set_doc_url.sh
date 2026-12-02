#!/bin/bash
set -e

# Arguments #2-#4 are no longer used; the template still passes them so that its
# call also suits the script of the emsdk image tag it pins.
PROJECT_DIR="${1:?Missing arg #1 specifying a project source directory}"
REPLACE_ENV_NAME="${5:-GEN_DOC_URL}"
REPLACE_FILE_PATH="${6:-${PROJECT_DIR}/README.md}"
# Callers that predate arguments #7 and #8 pass six arguments; they get the URL
# the template computes from the job's predefined variables. An argument #8
# passed empty stays empty.
PAGES_URL="${7:-${CI_PAGES_URL:-}}"
COMMIT_TAG="${8-${CI_COMMIT_TAG:-}}"
if [ -z "${PAGES_URL}" ]; then
  echo "Missing arg #7 pointing the GitLab Pages URL of the project, and CI_PAGES_URL is not set either" >&2
  exit 1
fi

pushd "${PROJECT_DIR}"

# A release's documentation is published at <pages-url>/<tag>/ (.npm_release_docs_pages_template);
# other builds point at the site's list of releases
if [ -n "${COMMIT_TAG}" ]; then
  DOC_URL="${PAGES_URL%/}/${COMMIT_TAG}/"
else
  DOC_URL="${PAGES_URL%/}/"
fi

echo "Documentation url: ${DOC_URL}"

sed -i "s<\${${REPLACE_ENV_NAME}}<${DOC_URL}<g" "${REPLACE_FILE_PATH}"
if grep -q "\${${REPLACE_ENV_NAME}}" "${REPLACE_FILE_PATH}"; then
  echo "Failed to replace the documentation url in ${REPLACE_FILE_PATH}"
  exit 1;
fi # Ensure that the placeholder was replaced

echo "Replaced the documentation url: \"\${${REPLACE_ENV_NAME}}\" => \"${DOC_URL}\" in file: \"${REPLACE_FILE_PATH}\""

popd

echo ${REPLACE_ENV_NAME}="${DOC_URL}" > "gen_doc.env"
