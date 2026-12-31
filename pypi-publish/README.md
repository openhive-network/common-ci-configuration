# pypi-publish: publishing the Python packages to PyPI

The manual job `publish_pypi` uploads the Python packages listed in
[packages.json](packages.json) to pypi.org. It takes the files from the artifacts
of the protected tag pipelines of the packages' projects and compares every
uploaded file's sha256 with what PyPI serves afterwards.

This page says how to use it. The reference, with every check, every error
message and the settings the job needs, is
[docs/pypi-publishing.md](../docs/pypi-publishing.md).

## What is in this directory

- `packages.json`: the packages, in publication order. For each: `name`, the
  GitLab `project` that builds it, the `jobs` whose artifacts hold its files, and
  `artifactPath`, the directory of those files in the artifacts.
- `requirements.txt`: the pinned `uv` the job uploads with.

One call does the whole publication:
[scripts/bash/pypi-publish.sh](../scripts/bash/pypi-publish.sh) installs the pinned
`uv` and runs [scripts/python/pypi-publish.py](../scripts/python/pypi-publish.py),
which checks the release and uploads. The job `publish_pypi` in
[.gitlab-ci.yml](../.gitlab-ci.yml) is that call in the `python-test-tools` image;
the same call in the same image publishes by hand (below).

## How a release is expressed

A release `X` (for example `1.28.10`) is a set of tags:

- this repository: the protected tag `X`. The job exists only in that tag's
  pipeline;
- a project that follows the release numbering: the protected tag `X` on the
  commit its package was built from;
- a project with its own numbering (wax: `2.1.0`): its own protected version tag,
  plus the protected tag `ccc-alias-X` on the same commit. The alias only points;
  the files come from the pipeline of the version tag.

A project with neither `X` nor `ccc-alias-X` fails the run. To leave a package
out of a release, remove it from `packages.json` before tagging this repository.

## Publishing a release

1. Tag the projects. For a project with its own numbering add the alias as a
   lightweight tag on the commit of its version tag, without starting a pipeline:

   ```bash
   git fetch --tags origin
   git tag ccc-alias-1.28.10 "2.1.0^{commit}"
   git push -o ci.skip origin ccc-alias-1.28.10
   ```

2. Wait until the tag pipelines of the projects have built the wheels.
3. Tag this repository: protected tag `X` on a commit of `develop`.
4. Trial run: in the tag's pipeline run `publish_pypi` with no variable. Nothing
   is uploaded. Read the plan it prints: for every package the tag it found, the
   pipeline and jobs, the files with their sha256, and whether each file would be
   uploaded or is already on PyPI. If a check fails, the job fails and says what
   is missing; fix that and run it again.
5. Create a PyPI API token for this publication only. It must cover every
   package of the plan.
6. Publish: on the page of the finished trial job select *Retry job with
   modified values*, add the variable `PUBLISH_PYPI_TOKEN` with the token as its
   value, and run the job. It repeats every check, then uploads in the order of
   `packages.json` and reads every file's sha256 back from PyPI.
7. Revoke the token on pypi.org as soon as the job has finished. GitLab keeps
   the value with the job, unmasked.

`PUBLISH_PYPI_TOKEN` is the only input. Without it the job is a trial run; with
it the job publishes. There is no other mode and no switch to skip a package or
a check.

## Publishing by hand, without the job

The job only supplies the environment: the image named by
`PYTHON_TEST_TOOLS_IMAGE` and a checkout of the release tag. The same script run
by hand in that image does the same checks and the same uploads, and the PyPI
token then never reaches GitLab.

Steps 1 to 3 above stay as they are: the release is still the protected tag `X`
of this repository. Then, on a machine with Docker:

```bash
git clone https://gitlab.syncad.com/hive/common-ci-configuration.git
cd common-ci-configuration
git checkout 1.28.10                      # the release tag, nothing else

read -rs GITLAB_TOKEN && export GITLAB_TOKEN    # personal access token, read_api

publish() {
  docker run --rm -e GITLAB_TOKEN -e PUBLISH_PYPI_TOKEN -v "$PWD":/ccc -w /ccc \
    registry.gitlab.syncad.com/hive/common-ci-configuration/python-test-tools:develop@sha256:e5aaa4011558743454a72f7ea7ad4ccfc8c5e5fb957f8c4b5057dc980714d68c \
    scripts/bash/pypi-publish.sh 1.28.10
}

publish                                    # trial run: checks and plan, no upload

read -rs PUBLISH_PYPI_TOKEN && export PUBLISH_PYPI_TOKEN
publish                                    # publishes
unset PUBLISH_PYPI_TOKEN                   # and revoke the token on pypi.org
```

The image is named by its digest, the one the job runs in: the tag `develop`
moves, and can be pushed again by anyone who may push to this registry.

`read -rs` keeps both tokens out of the shell history, and `-e NAME` without a
value hands them to the container without putting them on a command line.

With the token the script publishes only when the checkout is the unchanged
commit of the protected tag `X` of this repository; a trial run has no such
condition. The GitLab token must belong to a member of every listed project
(Reporter or higher), because their pipelines are not public.

## What the job refuses to do

Every check of every package runs before the first upload; one failure uploads
nothing. The job stops when:

- the tag `X` of this repository names a commit that is not in `develop`, the
  default branch;
- a project has neither tag `X` nor `ccc-alias-X`, or the tag is not protected;
- the commit of an alias carries no other protected tag, or more than one;
- a listed job is missing from the version tag's pipeline, did not succeed, or
  its artifacts have expired and PyPI does not have that version yet;
- a file's version differs from the version tag;
- PyPI already has a file of that name with another sha256.

A package whose artifacts have expired but whose version is already on PyPI is
left as it is; the plan lists PyPI's files and says they were not compared with
the tag's build. A file PyPI already has with the same sha256 is skipped, so a publication that
stopped half way is completed by running the job again.

## Before the first use

The job needs settings that are not part of this repository's code: protection
of the release tags here and of `ccc-alias-*` in the projects, access of this
project's job token to the projects' pipelines and artifacts, and a workflow rule
in the projects so that an alias starts no pipeline. They are listed under
"Required settings" in [docs/pypi-publishing.md](../docs/pypi-publishing.md),
with the security notes.

## Adding or removing a package

Change `packages.json` in a merge request to `develop` before the release is
tagged. The tagged commit fixes the list for that release.
