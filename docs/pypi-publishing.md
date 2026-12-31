# Publishing Python packages to PyPI

The manual `publish_pypi` job of this repository uploads the Hive Python
packages to PyPI. It takes the files from the artifacts of the wheel build jobs
in each project's **protected tag pipeline**, checks them, and uploads them with
`uv publish`. It runs only here: it starts nothing in any other repository.

- Script: `scripts/bash/pypi-publish.sh`, the one call the job makes and the call for publishing by hand
  ("Running it by hand"); it runs `scripts/python/pypi-publish.py` (tests: `tests/test_pypi_publish.py`)
- Package list: `pypi-publish/packages.json`
- Job: `publish_pypi` in `.gitlab-ci.yml`; `pypi-publish/requirements.txt` pins `uv`

Scope: pypi.org only. There is no TestPyPI mode. npm packages keep their own
flow (`docs/npmjs-staged-publishing.md`).

## A release is a set of tags

A release `X` (for example `1.28.10`) is a **protected tag `X` of this
repository**. The job exists only in the pipeline of such a tag, and the tagged
commit fixes the script and the package list.

Every project in the package list says with a tag of its own which commit
belongs to release `X`:

- **A project that follows the release numbering** has the protected tag `X` on
  the commit its package was built from (hive: tag `1.28.10`).
- **A project that numbers its releases itself** keeps its own protected version
  tag (wax: `2.1.0`) and gets one more tag on **the same commit**:
  `ccc-alias-X` (wax: `ccc-alias-1.28.10`). The alias only points. The files
  come from the pipeline of the version tag, never from a pipeline of the alias.

For every package the job looks in the package's project for tag `X`. Only if
there is none, it looks for tag `ccc-alias-X`. A project with neither fails the
whole run: to leave a package out of a release, remove it from
`pypi-publish/packages.json` before tagging this repository.

Rules for the alias:

- `ccc-alias-X` must be a protected tag.
- Its commit must carry exactly one other protected tag, the version tag. None,
  or several, is an error. Other `ccc-alias-*` tags on that commit do not count:
  one version of a project can belong to several releases.
- The version in every file name must equal the version tag (`2.1.0`), not `X`.

## Step by step

1. **Tag the projects.** In every project of the package list, create the
   protected tag `X`, or the alias for a project with its own numbering:

   ```bash
   git fetch --tags origin
   git tag ccc-alias-1.28.10 "2.1.0^{commit}"       # lightweight, on the commit of the version tag
   git push -o ci.skip origin ccc-alias-1.28.10    # see "Pipelines of the alias" below
   ```

2. **Wait for the tag pipelines** of the version tags (`X`, or the project's own
   version tag). The wheel build jobs listed in `packages.json` must succeed.
3. **Tag this repository**: protected tag `X` on a commit of `develop` (see
   "In this repository" for why `develop`). Its pipeline contains the manual job
   `publish_pypi` (stage `maintenance`).
4. **Trial run.** Run `publish_pypi` with no variable. It runs every check,
   uploads nothing, and prints the plan: for each package the tag found for the
   release (and the version tag an alias points to), the pipeline, the jobs, the
   files with their sha256, and for each file whether it would be uploaded or is
   already on PyPI. Read it. If a check fails, the job fails and shows for
   every package what stopped it.
5. **Create a PyPI token** for this publication only (pypi.org > Account
   settings > API tokens). It must cover every package of the plan; PyPI tokens
   are either for one project or for the whole account, so in practice it is an
   account-wide token of an owner of all the packages.
6. **Run the job again with the token.** On the page of the finished trial job
   select *Retry job with modified values* (the arrow next to *Retry*), add the
   variable `PUBLISH_PYPI_TOKEN` with the token as its value, and select *Run job
   again*. The job repeats every check and then uploads, in the order of the
   list. (A job that has not run yet takes variables too: select the job's
   **name** in the pipeline view, not the play button, and fill in the form. The
   API equivalent is `POST /projects/:id/jobs/:job_id/play` with
   `job_variables_attributes`.)
7. **Revoke the token** on pypi.org as soon as the job has finished. The job
   ends with the links `https://pypi.org/project/<name>/<version>/` and this
   reminder.

GitLab has no description field for a variable given to a manual job (only
pipeline-level variables have one), so the output of the trial run is the
instruction: it ends with steps 5 to 7. The dialog GitLab shows before the job
starts (`manual_confirmation`) names the variable too.

## The one variable

| `PUBLISH_PYPI_TOKEN` | What the job does |
|---|---|
| absent or empty | Trial run: all checks, the plan, no upload. |
| a PyPI API token (`pypi-...`) | The same checks, then the upload to pypi.org. |

There is nothing else to set: no mode, no per-package switch, no way to skip a
check.

## Checks

All of them run for all packages before the first upload. One failure means
nothing is uploaded.

Before the packages: the tag `X` of this repository must name a commit that is
in the default branch (`develop`), where the script and the package list were
reviewed. A tag on any other commit stops the run, trial run included.

1. The project has the protected tag `X`, or a protected `ccc-alias-X` whose
   commit carries exactly one other protected tag. The version tag's name is a
   version (PEP 440).
2. The version tag has a pipeline at the tag's commit. The **newest** such
   pipeline is the release build; a pipeline of the alias, of a branch that
   carries the tag's name, or of a commit the tag pointed to earlier is never
   used. There is no fallback to an older pipeline.
3. Every job listed for the package is in that pipeline, built from that tag,
   and successful. The pipeline's overall status is shown in the plan but not
   checked: only the listed jobs decide.
4. The jobs' artifacts still exist. One exception: when they have expired and
   PyPI already has the version of the version tag, the package is left as it
   is. A release often carries a package that did not change since an earlier
   one (the runtime, for example), whose artifacts are long gone, and building
   it again would give other bytes than the published ones. The plan lists
   PyPI's files for that version with their sha256 and says that they were not
   compared with the tag's build. While the artifacts exist, the comparison of
   check 6 applies as for any other package.
5. Every file is a file of this package, and its version equals the version tag
   after PEP 440 normalisation (`1.28.10-rc0` equals `1.28.10rc0`, `v1.28.8.2`
   equals `1.28.8.2`).
6. PyPI does not already hold a file of the same name with another sha256.

### Which files are published

The wheels (`*.whl`) and sdists (`*.tar.gz`) that lie **directly** in the
package's `artifactPath` in the artifacts of its listed jobs. Everything else in
the artifacts is ignored: files in other directories or in subdirectories,
`build_wheel.env`, logs. A wheel or sdist of another distribution directly in
`artifactPath` is an error.

Checked in December 2026, in the artifacts of the jobs of hive/hive,
hive/beekeeper, hive/wax and hive/clive and in the job definition of
hive/wax-spec-generator (its artifacts had expired): every listed job leaves
exactly one wheel in its `artifactPath` and no sdist. The two `build_wheel` jobs
of hive/wax also carry build logs, generated sources and, in another directory,
a wheel of `hiveio-api`; none of that is in `python/wax/dist`, so none of it is
published.

## Uploading

In the order of the list, one file at a time, with `uv publish` (it reads the
metadata from the wheel itself, unlike `poetry publish`). A file PyPI already
holds with the same sha256 is skipped, so a publication that stopped half way is
completed by running the job again. After each upload the job reads the file's
sha256 back from PyPI's JSON API (retrying for up to four minutes) and compares
it. A mismatch, or a failed upload, stops the run; the remaining files are not
attempted.

The token is passed to `uv` in its environment (`UV_PUBLISH_TOKEN`). It is never
part of a command line, and everything the job prints has the token, and
anything shaped like a PyPI token, replaced by `[REDACTED]`.

## Messages and what to do

| Message | What to do |
|---|---|
| `P has neither tag X nor tag ccc-alias-X` | Tag the release in that project (step 1) and run the job again. To release without the package, remove it from `packages.json` on `develop`, delete tag `X` of this repository and create it again on the new commit (this repository's tag builds nothing, so moving it loses nothing). |
| `tag T of P is not protected` | Only protected tags count. Add the tag pattern to the project's protected tags ("In the source projects"). |
| `the commit of tag ccc-alias-X of P carries no other protected tag` | The alias is on the wrong commit, or the version tag is not protected. The alias must sit on the commit of the project's protected version tag. |
| `... carries N other protected tags (...): which one is the version is ambiguous` | Two version tags share the commit (for example a release candidate and the final version). The job does not choose. Use tag `X` itself in that project, or release from a commit with one version tag. |
| `tag T of P is not a version (PEP 440)` | The version tag found is not a version number. See the two rows above. |
| `P has no pipeline of tag T at the tag's commit` | Wait for the tag's pipeline. If the tag was moved or pushed with `ci.skip`, start a pipeline on the tag (*Build > Pipelines > New pipeline*). |
| `pipeline N of tag T of P has 0 jobs named 'J' built from the tag` | The job name in `packages.json` does not match the pipeline (matrix jobs are listed with their suffix, `build_wheel: [3.12]`), or the job did not run for this tag. |
| `job 'J' ... is S, not success` | Fix or retry that job in the tag's newest pipeline, or start a new pipeline on the tag. |
| `the artifacts of job ... have expired` | PyPI does not have that version yet (with the version on PyPI the package is left as it is, check 4). Start a new pipeline on that tag in the project and run the job again. See "Artifact lifetime" to prevent it. |
| `pypi.org already has F with another sha256` | That file name is taken by other bytes, for example an upload by hand or from the GitLab package registry. A file on PyPI cannot be replaced. Release a new version of that project, or remove the package from `packages.json` for this release. |
| `F has version V, not the version of tag T` | The job built another version than its tag. The builds derive the version from the newest tag in the repository, so a job retried after a newer tag builds that tag's version. Start a new pipeline on the tag. |
| `F is not a file of NAME` | `artifactPath` holds a wheel of another distribution. Correct `packages.json` or the project's build. |
| `the artifacts of job ... have no wheel or sdist in DIR/` | `artifactPath` in `packages.json` is not where the job leaves its wheel. |
| `cannot read ...: HTTP 403 ...` or `HTTP 404 404 Project Not Found`, `pipeline N ... shows no jobs` | The job's token may not read that project, or the project path in `packages.json` is wrong. See "Job token access". |
| `two jobs of tag T built F with different content`, `... hold F twice`, `... are not a zip archive` | The artifacts are not what a wheel build leaves. Look at the jobs' artifacts in the project. |
| `.../packages.json: ...` | The package list of the tagged commit is faulty. Correct it on `develop` and move the tag. |
| `CI_COMMIT_TAG is not set`, `CI_API_V4_URL is not set` | The script was run outside a tag pipeline. |
| `PUBLISH_PYPI_TOKEN is not a PyPI API token` | The value given does not start with `pypi-`. |
| `publishing runs only in a job on a protected tag` | The token was given outside the job, or the tag is not protected. |
| `UPLOAD FAILED`, `SHA256 MISMATCH`, `does not list it yet` | See the output of `uv` above the summary. Files uploaded before the failure stay published; running the job again uploads only what is missing. For a mismatch, stop and investigate before anything else. |

## Excluding or adding a package

`pypi-publish/packages.json` is part of the tagged commit, so the tag of this
repository also fixes the set of packages. Change the file on `develop`
**before** tagging.

To leave a package out of one release, remove its entry, tag, and put the entry
back afterwards. To add a package, add an entry at its place in the publication
order (a package after the packages it depends on):

```json
{
  "name": "hiveio-example",
  "project": "hive/example",
  "jobs": ["build_wheel"],
  "artifactPath": "dist"
}
```

- `name`: the name on PyPI.
- `project`: path of the GitLab project that builds it.
- `jobs`: the job names exactly as GitLab shows them. A matrix job is listed
  once per instance, with its suffix: `"build_wheel: [3.12]"`,
  `"build_wheel: [3.14]"`. Their files together are the package's files.
- `artifactPath`: directory, relative to the project root, that holds the
  wheels in the job's artifacts.

Then apply "In the source projects" to the new project. The script contains no
project or package names; the list is the only place.

## Required settings

### In this repository

- **Protect the release tags.** Today this project protects no tag: every
  existing tag reports `protected: false`. Until a rule exists the job appears
  in no pipeline. *Settings > Repository > Protected tags*: add a pattern that
  matches the release names, for example `1.*` (it matches `1.28.10` and
  `1.28.10-rc0`), *Allowed to create*: Maintainers. Whoever may create the tag
  may run the job, and nobody else.
- **Tag a commit of `develop`.** The script refuses a release tag whose commit
  is not in the default branch. A tag pipeline of this project also evaluates
  the image build rules, which compare the tagged commit with `develop`. For a
  commit in the history of `develop` nothing differs and no image is built: the
  pipeline has the lint jobs, `psql_image_test`, the manual
  `buildkit_cache_cleanup` and `publish_pypi`. A tag on a commit outside
  `develop` (the tags on `main` did this) builds every image whose sources
  differ from `develop`.
- The job runs on the trusted runners (`$RUNNER_TRUST` is `trusted` on a
  protected tag, `docs/runner-trust.md`), in the `python-test-tools` image
  named by its digest in the job, and installs `uv` from PyPI at the version and sha256 pinned in
  `pypi-publish/requirements.txt`.
- **Protect the container tags the release goes through.** This project
  protects no tag of its container registry, so every Developer can push another
  image under `python-test-tools:develop`, the image this job runs in with the
  PyPI token, and under the tags the wheels are built in (hive/hive:
  `ci-base-image:pypa_2_28-pg18-7`). *Settings > Packages and registries >
  Container registry > Protected container tags*. The job and the by-hand call
  name `python-test-tools` by digest, which settles it for the image that gets
  the token, but not for the images the wheels are built in: those are named by
  tag in the projects, and whoever can push to this registry can change a wheel
  without touching a tag. A digest also stops being pullable once the registry's
  cleanup removes the untagged image, so the reference has to be moved, by hand,
  when `python-test-tools:develop` is rebuilt.
- **Who is a Maintainer here.** The Maintainers of this project create the
  release tag, run the job, change the protection rules and merge into `develop`,
  whose templates build the wheels of hive/hive, hive/wax-spec-generator and
  hive/clive. An automation account with that role (`aidev-bot` has it here and
  in hive/wax and hive/beekeeper) can do all of it.

### In the source projects

Every project of `packages.json`. None of this can be set from here.

**Protected tags.** The version tags are protected already (patterns such as
`1*`, `2*`, `v*`). A project that needs aliases also protects `ccc-alias-*`,
*Allowed to create*: Maintainers. Add the rule before the first alias exists:
protection goes by name, so a tag somebody created earlier under that name
becomes protected with the rule.

**Pipelines of the alias.** A pushed tag starts the project's tag pipeline, with
its build and deploy jobs; for an alias that is unwanted. Each project has its
own `workflow:rules`, so this cannot be switched off from here.

- Lasting: one rule, first in the project's `workflow:rules`:

  ```yaml
  workflow:
    rules:
      - if: $CI_COMMIT_TAG =~ /^ccc-alias-/
        when: never
      # ... the project's existing rules
  ```

  hive/wax, hive/beekeeper and hive/hive have their own `workflow:` block.
  hive/clive and hive/wax-spec-generator take theirs from GitLab's
  `Workflows/Branch-Pipelines` template and have to define the block themselves
  (the rule above, then `- if: $CI_COMMIT_TAG` and `- if: $CI_COMMIT_BRANCH`).
- Until then: push the alias with `git push -o ci.skip origin ccc-alias-X`.
  GitLab then runs no job for the tag (it records the pipeline as skipped). It
  works only for a push from git, not for a tag created in the web interface,
  and depends on the person remembering it.

**The alias is a lightweight tag on the commit of the annotated version tag**
(`git tag ccc-alias-X "<version tag>^{commit}"`; without `^{commit}` the alias
points at the version tag's tag object and shares its date). The version scripts
take the newest tag of the repository:
`scripts/bash/npm-helpers/npm_generate_version.sh` takes the first tag of
`git for-each-ref --sort=-creatordate` and, for npm projects, the version-like
part of its name, which for `ccc-alias-1.28.10` is `1.28.10`. A lightweight tag
has its commit's date, an annotated tag the date it was made, so a lightweight
alias sorts below the annotated version tag on the same commit and changes no
version. An annotated alias would be the newest tag and would turn later builds
into `1.28.10`. `poetry-dynamic-versioning` behaves the same way in a project
whose tag pattern is not anchored at the start (hive/wax); with the pattern
`default-unprefixed` it ignores the alias. If the version tag is lightweight as
well, both have the same date and the order is an accident: use annotated
version tags.

**Build on the tag, always.** The publisher takes the artifacts of the tag
pipeline's job, but a job may itself take its file from somewhere else.
hive/hive's `hiveio_api_package` reuses a wheel of the same version when the
package registry already has one, and a branch pipeline can put it there
(hiveio-api 1.28.10 came from a branch pipeline that way). On a protected tag
such a job has to build.

**Job token access.** The job reads the projects with its CI job token, which
has the rights of the person who runs the job, limited to what each project
allows job tokens of other projects. Measured on this instance (GitLab 19.6,
pipelines not public) with a job of this project:

| Call | Anonymous | Job token of this project |
|---|---|---|
| A tag, the tags, with their `protected` flag | yes | yes |
| Pipelines of a tag, one pipeline, the jobs of a pipeline | no | yes where the project's CI/CD is visible to everyone with access; hive/hive: 403, `read_pipelines` / `read_jobs` required |
| Job artifacts | no | 403 in every project, `read_jobs` required |

So in each project, once: *Settings > CI/CD > Job token permissions > CI/CD job
token allowlist > Add*, project `hive/common-ci-configuration`, with the default
permissions or the fine-grained ones **Jobs: Read** and **Pipelines: Read**. And
the person who runs the job must be a member of each project with at least the
Reporter role, because the pipelines are not public.

**Artifact lifetime.** The files must still exist when the job runs.
`.build_wheel_template` (`templates/python_projects.gitlab-ci.yml`) keeps its
artifacts for **one month on a protected tag** and one week on every other ref.
The month covers the time between tagging the first project and publishing with
as much again to spare: in the December 2026 round the first project was tagged
two weeks before the publication, and by then the one-week artifacts of three of
the six listed jobs were gone.

GitLab accepts no variable in `artifacts:expire_in` ("should be a duration") and
`rules:` cannot set `artifacts`, so the template includes one of two small files
by `include:rules`: `python_wheel_artifacts_release.gitlab-ci.yml` on
`$CI_COMMIT_TAG && $CI_COMMIT_REF_PROTECTED == "true"`, otherwise
`python_wheel_artifacts_default.gitlab-ci.yml`. Protected branches keep one
week: the publisher never reads a branch pipeline.

This reaches a job only if it extends `.build_wheel_template`, does not set
`artifacts:expire_in` itself, and runs in a pipeline created after its project
picked up the template. Today:

| Job | Lifetime on a protected tag |
|---|---|
| hive/wax-spec-generator `build_runtime_wheel`, hive/clive `build_wheel` | one month (they include this repository's templates from `develop`) |
| hive/beekeeper `build_beekeepy_wheel` | one month once beekeeper moves the commit it pins this repository at |
| hive/hive `hiveio_api_package` | one week: `.hiveio_api_package_template` sets `expire_in: 1 week`; remove that line |
| hive/wax `build_wheel`, `build_test_tools_wheel` | one week: both set `expire_in: 1 week`, and wax pins this repository by commit; remove the lines and move the pin |

For a tag that is already built, *Keep* on the job's page stops its artifacts
from expiring.

## Security notes

- **Who can publish.** Someone who may run a job on a protected tag of this
  repository (those allowed to create the tag) and who holds a valid PyPI token
  for the packages. Either alone is not enough.
- **What is published.** Only files built by a listed job in the pipeline of a
  protected tag of a listed project, with the version of that tag. An alias
  supplies nothing itself; it selects a commit that already has a protected
  version tag.
- **Why job artifacts and not the GitLab package registry.** A package in a
  project's registry does not inherit the protection of the tag that built it.
  Whoever may publish packages there can delete a version and upload other bytes
  under the same number, and the group-level index merges the registries of all
  projects. A job's artifacts cannot be replaced, and the job is tied to its
  pipeline, ref and commit. The difference is real: `hiveio-beekeepy` 1.28.10 on
  PyPI is the file of the package registry, which is not the file the tag
  pipeline's `build_beekeepy_wheel` job built (the publisher reports "another
  sha256" for it).
- **One-time token.** GitLab stores a variable given to a manual job with the
  job, does not mask it in the log, and shows it again in the *Retry job with
  modified values* form to members who may run the job. A plain *Retry* runs the
  job again with the same token. Create the token for one publication and revoke
  it when the job ends; PyPI scopes a token to one project or to the whole
  account, so a token for all the listed packages is an account-wide one.
  Publishing by hand ("Running it by hand") keeps the token out of GitLab
  altogether. The script removes the variable from its own
  environment, hands it only to `uv`, and redacts it from all output. Never run
  the job with `CI_DEBUG_TRACE`: debug logging prints every variable.
- **The person who runs the job is trusted.** A variable given to a manual job
  overrides nearly every other variable, the predefined ones the script reads
  included (`CI_COMMIT_TAG`, `CI_API_V4_URL`). Give the job `PUBLISH_PYPI_TOKEN`
  and nothing else. The job has `needs: []`, so no other job can hand it
  variables through a dotenv report.
- **What is not protected.** The job trusts the listed projects' protected tags
  and their CI: whoever can push a protected tag there, or change what the wheel
  job builds on it, decides what is published. It trusts the tagged commit of
  this repository (the script, the package list, the job), the
  `python-test-tools` image at the digest the job names, and the runner: the isolation of jobs on the
  trusted runners has not been examined. It does not verify the content of a wheel
  (dependencies, metadata, whether it installs from PyPI alone); do that before
  running the job with the token. It cannot take anything back: a published file
  name is used up for good.
- **Leftovers of the old flow.** While the projects still have their
  `deploy_*_to_pypi` jobs and `PYPI_AUTHORIZATION_TOKEN` variables, PyPI can be
  reached without this job. Remove both once this job is in use.

## Running it by hand

`scripts/bash/pypi-publish.sh` is the whole publication in one call: it installs
the pinned `uv` (`pypi-publish/requirements.txt`) and runs
`scripts/python/pypi-publish.py`. The job calls it without arguments. Outside a
job it takes the release as its argument:

```bash
read -rs GITLAB_TOKEN && export GITLAB_TOKEN    # personal access token, read_api
scripts/bash/pypi-publish.sh 1.28.10
```

It needs the environment the job has, which is the `python-test-tools` image
(Python, pip, git) at the digest the job names; `pypi-publish/README.md` has the
`docker run` call. Any environment with those three does for a trial run.

Outside a job the wrapper sets what GitLab sets in one: `CI_COMMIT_TAG` from the
argument, `CI_COMMIT_SHA` from `git rev-parse HEAD`, and `CI_API_V4_URL` and
`CI_PROJECT_PATH` to this instance and this repository unless they are given.
GitLab is read with the personal token (the tags are readable without one, the
pipelines, jobs and artifacts are not), PyPI anonymously.

Without `PUBLISH_PYPI_TOKEN` it is a trial run from whatever is checked out.
With it, the conditions of the job apply, read from GitLab instead of taken from
the job:

- this repository has the protected tag `X` (the job: `CI_COMMIT_REF_PROTECTED`);
- the checkout is at that tag's commit and has no uncommitted change, so the
  script and the package list are the ones of the release.

What differs from the job: the token is in the environment of one process on the
publisher's machine and never stored by GitLab, and nothing on GitLab's side
stops a person with a PyPI token from running something else. The two conditions
above guard against a mistake, not against the person who runs the script.
