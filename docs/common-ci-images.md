# Common CI Images

Docker images built by common-ci-configuration for use across Hive blockchain CI/CD pipelines.

## Image Registry

All images are published to:
```
registry.gitlab.syncad.com/hive/common-ci-configuration/<image-name>:<tag>
```

Version tags are published only from the default branch (`develop`); every CI
build additionally pushes a commit-SHA tag for traceability. Version defaults
live in `docker-bake.hcl`.

## Build Images

### ci-base-image

**Base:** quay.io/pypa/manylinux_2_28 (AlmaLinux 8, glibc 2.28)

Primary build environment for hive/wax C++ compilation and Python testing.
Binaries built here run on any distro with glibc >= 2.28 (the manylinux
portability floor).

**Python:** all CPython versions 3.9-3.14 (+ 3.14t free-threaded) preinstalled;
default 3.14, selectable at runtime via the `PYTHON_VERSION` environment
variable (`select-python` wrapper).

**Includes:**
- C++ build toolchain (gcc-toolset, cmake 3.28.6, ninja, sccache, clang 21);
  sccache is `SCCACHE_VERSION` (see "sccache" below)
- Boost 1.90.0 (built from source, static, -fPIC), OpenSSL, snappy, zopfli
- Prebuilt RocksDB (commit-hash-indexed) and the aarch64 buildroot cross
  toolchain (`/opt/hive/cross/aarch64`), whose sysroot carries the same Boost
  version (since `pypa_2_28-pg18-7`; earlier tags ship Boost 1.88 there)
- Poetry, Docker CLI + buildx (`DOCKER_VERSION`, `DOCKER_BUILDX_PLUGIN_VERSION`), PostgreSQL 18 client libraries

**Current version:** `pypa_2_28-pg18-7` (aarch64 sysroot on Boost 1.90.0;
sccache 0.19.0 since `pypa_2_28-pg18-6`; `pypa_2_28-pg18-5`
and older ship sccache 0.8.1; `pypa_2_28-pg18-4` is the canonical tag that
superseded `pypa_2_28-4`, `pypa_2_28-pg18-3` and `pypa_2_28-pg18-arm-1`)

**Used by:** hive and wax build/test pipelines, and all Python jobs via
`templates/python_projects.gitlab-ci.yml` (`PYTHON_IMAGE`, tag `PYTHON_IMAGE_TAG`:
`:pypa_2_28-pg18-7`; it moves only after the tag is published, see "Moving
templates to a new image tag"). `.configuration_template` builds its venv with
`python${PYTHON_VERSION}` and fails, naming the version and the job image, when
that interpreter is missing or reports another version, so a job that overrides
`PYTHON_IMAGE` with an image without the wrapper still gets the version it asks for.

### ci-base-image-ubuntu

**Base:** Ubuntu 26.04 (phusion/baseimage:resolute)

Ubuntu-based build/test environment for HAF. Exists because HAF builds hived
inside Ubuntu containers and its replay/test jobs run those binaries directly -
the glibc of builder and runtime must match (manylinux glibc 2.28 cannot run
Ubuntu-built binaries).

**Python:** 3.14 (native system python3 on 26.04 - no deadsnakes PPA)

**Includes:**
- Distro toolchain: gcc 15.2, clang/clang-tidy/lld 21, CMake 4.2, Boost 1.90
- libpqxx 7.10 (built from source), PostgreSQL 18 dev packages (pgdg)
- Poetry, Docker CLI + buildx (`DOCKER_VERSION`, `DOCKER_BUILDX_PLUGIN_VERSION`), sccache (`SCCACHE_VERSION`), websocat, faketime

**Current version:** `ubuntu26.04-pg18-3` (sccache 0.19.0; `ubuntu26.04-pg18-2`
and older ship sccache 0.8.1). Published as its own repository,
`registry.gitlab.syncad.com/hive/common-ci-configuration/ci-base-image-ubuntu:<tag>`,
not as a tag of `ci-base-image`.

**Used by:** haf and hafah pipelines (`HIVE_CI_BASE_IMAGE` / `PYTHON_IMAGE` /
builder images) and hive's fc canary job.

### docker-builder

**Base:** python-test-tools (Ubuntu 26.04, Python 3.14), plus the static docker
CLI, buildx and compose of docker:<DOCKER_VERSION>-cli (`DOCKER_VERSION`,
`DOCKER_COMPOSE_PLUGIN_VERSION`, `DOCKER_BUILDX_PLUGIN_VERSION` in
docker-bake.hcl) and its entrypoint

CI image for building Docker images using BuildKit and for jobs that drive a
DinD service (HAF-app e2e/tavern tests). Runs as non-root user `hived`
(UID 1000) with sudo access.

**Includes:** everything in python-test-tools (the venv is owned by `hived`, so
jobs can `pip install` their own test packages), bash, git, curl, sudo,
util-linux (NFS flock), JMeter + m2u, openjdk 21

It is built on python-test-tools - rather than e2e jobs running
python-test-tools with a DinD service - because every existing consumer
already runs docker-builder with the DinD service and expects Python test
tooling in it (the Alpine image carried Python 3.12 for tavern/tox): keeping
the image name keeps them working while giving them the shared tool versions.

**Attestations:** buildx attaches its default provenance attestation, so a
pushed tag is an OCI index holding the image manifest plus an
`attestation-manifest` entry (`docker buildx imagetools inspect <tag>` shows
both). The image no longer sets `BUILDX_NO_DEFAULT_ATTESTATIONS`; the
`docker_image_jobs` template sets it to `"0"`. If attestations break a build or
a consumer that expects a plain manifest digest, set the CI/CD variable
`BUILDX_NO_DEFAULT_ATTESTATIONS=1` on the project or group (it overrides the
template value, no image rebuild needed). Never set it empty: buildx fails with
`invalid BUILDX_NO_DEFAULT_ATTESTATIONS`. Builds that pass `--provenance=false`
(this repository's bake jobs and `.docker_build_job_template`) are unaffected
either way. `.script_docker_setup_buildkit` logs the BuildKit version of the
builder it creates (the buildkit image is not pinned). Attestations had been disabled for a buildkit panic (`no ':' separator in digest ""`)
that no longer reproduces with the bake `DOCKER_BUILDX_PLUGIN_VERSION`.

**Used by:**
- `prepare_hived_image` jobs in hive/haf
- `prepare_haf_data` replay jobs
- Any job that builds Docker images via `docker buildx`

**Example:**
```yaml
build_image:
  image: registry.gitlab.syncad.com/hive/common-ci-configuration/docker-builder:latest
  services:
    - name: registry.gitlab.syncad.com/hive/common-ci-configuration/docker-dind:latest
      alias: docker
```

### docker-dind

**Base:** Alpine (docker:<DOCKER_VERSION>-dind, `DOCKER_VERSION` from docker-bake.hcl -
the same version as the CLI in docker-builder and haf-app-test-runner)

Docker-in-Docker service image. Used as a sidecar service for jobs that need to build/run Docker containers.

**Includes:** util-linux (for NFS flock support in cache operations)

**Note:** Exposes only port 2376 to work around GitLab Runner healthcheck issues.

### emsdk

**Base:** Debian (emscripten/emsdk)

WebAssembly build environment with Emscripten toolchain and pre-compiled dependencies.

**Includes:**
- Emscripten SDK (version configured in docker-bake.hcl)
- Node.js, pnpm and Playwright at the docker-bake.hcl tool versions; the only
  global pnpm packages are `playwright` and `@playwright/test`. TypeScript,
  rollup, typedoc and the like come from each project's own `package.json` and
  lockfile (`pnpm exec` / `pnpm run`), not from the image's PATH
- A preloaded pnpm store (`store-dir` is `~/.local/share/pnpm/preinstalled-store`)
  holding every package of the `pnpm-config/pnpm-workspace.yaml` catalogs at its
  catalog version, with its dependencies. A project's `pnpm install
  --frozen-lockfile` takes the packages its lockfile shares with the catalog
  from the store instead of downloading them, so it saves the most when the
  project's `npm-common-config` submodule is on the same catalog as the image.
  The manifest is generated at build time by
  `scripts/python/pnpm-catalog-manifest.py`, so a catalog change needs no
  Dockerfile change (it rebuilds the image). The `@hiveio` packages come from
  the hive GitLab npm registry, through the `@hiveio:registry` line of
  `pnpm-config/.npmrc`. With the Hive, React/Next, Vue/Nuxt and Tailwind
  catalogs (`5.0.2-9`) the catalog packages take about 330 MB (about 215 MB
  gzipped), up from about 100 MB (35 MB)
- Playwright's browsers belong to one Playwright version, so the
  `playwright-toolset` catalog in `pnpm-config/pnpm-workspace.yaml` (which
  consumers install their tests from) must equal `PLAYWRIGHT_VERSION`; a bump
  changes both, enforced by `tests/test_tool_versions_defined_once.py`.
  Consumers pick up the catalog by bumping their `npm-common-config`
  submodule; one still on an older catalog cannot launch the image's browsers
- Pre-compiled WASM libraries: Boost, OpenSSL, secp256k1
- Build tools: ninja, autoconf, libtool, protobuf, sccache (`SCCACHE_VERSION`)

**Current version:** `5.0.2-21` (`npm_generate_version.sh` takes the
version of a tag pipeline from the tag being built, `COMMIT_TAG`, instead of
the newest tag in the repository; `5.0.2-20` pins and records its preinstalled browser
extensions, Hive Keychain 4.1.7 and MetaMask 13.59.0.0, the versions
`5.0.2-19` carries, see "Browser extensions"; `5.0.2-19`: `npm_set_doc_url.sh` writes the GitLab Pages
URL of the release docs into READMEs instead of a wiki URL, and
`npm_push_doc.sh` is gone, see `docs/npm-release-docs.md`; `5.0.2-18` preloads hb-auth
1.28.4-rc0-stable.261123185133, whose `Client` has `checkCredential`,
`signWithCheck` and `getRequireActiveCheck`/`setRequireActiveCheck`;
`5.0.2-17` preloads healthchecker-component
2.0.3-stable.261120204600, whose `ApiSetsComponent` takes `labels` and
`setTitles` props, and next and eslint-config-next 16.4.5; `5.0.2-16` preloads
next and eslint-config-next 16.4.5, which fix GHSA-mfr8-8qww-v76h and
GHSA-vc7v-qv4w-wrv8; `5.0.2-15` has sccache 0.19.0; `5.0.2-14` and older ship
sccache 0.8.1; `5.0.2-14` preloads healthchecker-component
2.0.2-stable.261101230602, with API sets and a tailwindcss 4 peer; `5.0.2-13`'s
`npm_build_package.sh` also builds the workspace root of a single-package project; `5.0.2-12` preloads TypeScript
6.0.3, typedoc 0.28 and rollup-plugin-dts 6.5; `5.0.2-11` preloads the workerbee and hb-auth builds
that peer on wax 1.28.8; `5.0.2-10` preloads beekeeper 1.28.9-rc0, which the
catalog's pnpm `overrides` force over the wax signers' own beekeeper pin;
`5.0.2-9` adds the Hive, React/Next, Vue/Nuxt and
Tailwind catalogs to the store, with beekeeper 1.28.8; `5.0.2-8` preloads the store from the catalogs
of that time; `5.0.2-7` (Node 24.22.1) and `5.0.2-6` (Node 24.21.0) have only
Playwright in their store; `5.0.2-5` and older also install TypeScript, rollup,
typedoc and protobuf tooling globally, at versions of their own rather than the
catalog's; `5.0.2-4`: Node 24, Playwright 1.59; `5.0.2-3` has Node 22)

**Used by the templates:** `5.0.2-20` (`EMSCRIPTEN_IMAGE_TAG` in
`templates/npm_projects.gitlab-ci.yml`; it moves only after the tag is
published, see "Moving templates to a new image tag")

**Browser extensions:** `/home/emscripten/preinstalled_browser_extensions/`
holds Hive Keychain (`Hive-Keychain/`) and MetaMask (`Meta-mask/`) unpacked,
for consumers' browser tests to load, and `versions.txt` there names their
versions (`docker run --rm <image> cat
/home/emscripten/preinstalled_browser_extensions/versions.txt`):

| emsdk tag | Hive Keychain | MetaMask |
|-----------|---------------|----------|
| `5.0.2-21` | 4.1.7 | 13.59.0.0 |
| `5.0.2-20` | 4.1.7 | 13.59.0.0 |
| `5.0.2-19` (unpinned) | 4.1.7 | 13.59.0.0 |
| `5.0.2-18` (unpinned) | 4.1.5 | not recorded |
| `5.0.2-10` (unpinned) | 3.15.8 | not recorded |

`HIVE_KEYCHAIN_EXTENSION_VERSION` and `METAMASK_EXTENSION_VERSION` in
`docker-bake.hcl` declare the versions (each extension's `manifest.json`
`version`). `scripts/bash/npm-helpers/npm_download_browser_extensions.sh`
installs them and fails the build, naming the extension and both versions,
when an installed one has another version. The Chrome Web Store update
endpoint serves only the newest release, and the build fetches no release
artifacts from the extensions' own repositories (they are not checked to be
the packages the Store serves, which consumers test against), so both
extensions use the same two sources:

- **An earlier emsdk image** (`BROWSER_EXTENSIONS_SOURCE_IMAGE`, pinned by
  digest, now `5.0.2-19`): its unpacked extension is copied and kept while it
  has the declared version. This makes a rebuild reproducible after upstream
  releases, without vendoring the CRX files (tens of MB) in the repository.
- **The Chrome Web Store**, for an extension whose copy has another version:
  the deliberate bump path.

To bump an extension, set its declared version to the release the Store serves
now (a mismatch fails the build and names it), check consumers' browser tests
against it (Keychain 4.x, for example, closes `popup.html` pages and changed its
onboarding), and move the emsdk tag. After that tag is published, point
`BROWSER_EXTENSIONS_SOURCE_IMAGE` at it (with its digest, from `docker buildx
imagetools inspect`), so later rebuilds copy the bumped version instead of
downloading it again.

**Ubuntu release:** the image's Ubuntu (24.04 for emsdk 5.0.2) is chosen by the
upstream emscripten/emsdk image. The twiggy/bloaty builder stage builds on that
image itself instead of a separate Ubuntu tag, because binaries built on a
newer release (26.04, newer glibc) would not load in it.

**Used by:** wax and other WASM projects for building JavaScript/TypeScript packages.

### sccache

ci-base-image, ci-base-image-ubuntu and emsdk install the same sccache release,
`SCCACHE_VERSION` in `docker-bake.hcl` (0.19.0 since `pypa_2_28-pg18-6`,
`ubuntu26.04-pg18-3` and `5.0.2-15`). `SCCACHE_SHA256` beside it is the sha256
the release publishes for `sccache-v<version>-x86_64-unknown-linux-musl.tar.gz`
(its `.sha256` asset); the builds verify the downloaded tarball against it and
fail on a mismatch, and check that `sccache --version` reports
`SCCACHE_VERSION`. Bumping sccache changes both variables and moves the tag of
all three images (and then the templates' pins, see "Moving templates to a new
image tag"). `SCCACHE_DIR=/tmp/sccache` is set in ci-base-image; backends are
chosen by the jobs' `SCCACHE_*` environment (e.g. `SCCACHE_REDIS`,
`SCCACHE_WEBDAV_ENDPOINT`), whose names 0.19 keeps. sccache's cache keys
changed between 0.8.1 and 0.19, so the 0.19 images start from a cold cache once.

## Test Tools Images

Test and lint tool versions for hive repos are defined once, as variables in
`docker-bake.hcl` (`PYTEST_VERSION`, `RUFF_VERSION`, `NODE_VERSION`, ...).
These images are tagged `:<IMAGE_VERSION>` and `:develop` (moving) from the
default branch, and `:<commit-sha>` on every build. See the README for how
repos consume them and how to bump a tool.

Production/runtime Dockerfiles take Node from the same `NODE_VERSION`:
`templates/base.gitlab-ci.yml` exports it without the `v` as `NODE_IMAGE_VERSION`
(checked against `docker-bake.hcl` by `tests/test_tool_versions_defined_once.py`),
and `.docker_build_job_template` passes it to every build as the `NODE_VERSION`
build arg, so a downstream Dockerfile needs no version of its own:

```dockerfile
ARG NODE_VERSION
FROM node:${NODE_VERSION}-alpine
```

A `NODE_VERSION=...` in the job's `DOCKER_BUILD_ARGS` overrides it. Local-dev
hints (`.nvmrc`, volta, `engines`) should name only the Node major.

### python-test-tools

**Base:** python_development (Ubuntu 26.04, Python 3.14)

**Includes:** pytest, pytest-xdist, pytest-timeout, pytest-asyncio,
pytest-rerunfailures, pytest-cov, httpx (for `starlette.testclient`), tavern, deepdiff, jsondiff, prettytable,
ruff, mypy, pylint, yamllint, sqlfluff, tox (in `/python_venv`, first on PATH),
shellcheck, postgrest, psql (PGDG client), poetry, git, jq,
xmlstarlet. The `hived` user (UID 1000, HAF container convention) owns the venv,
so jobs in the images built on this one can `pip install` their own test
packages next to the tools.

**Used by:** `.haf_app_lint_bash`, `.haf_app_lint_sql`,
`.lint_code_with_ruff_template`, `.type_check_with_mypy_template`, this
repository's lint jobs, and as the base of docker-builder (tavern jobs).

**Published constraints:** the image carries its Python tools' versions as
pip constraints (`name==version` per tool, from the same `docker-bake.hcl`
variables): the label `io.hive.python-test-tools.constraints` and the file
`/etc/python-test-tools/constraints.txt`, which is also what the image's own
`pip install` installs from, so both name exactly the installed versions.

#### Installing the test tools in another image

A job that cannot run in python-test-tools (it needs a compiler or `7z` from
ci-base-image, runs a Python 3.12/3.14 matrix against a compiled wheel, or
builds a published image) installs the test tools with the constraints instead
of pinning them. Its versions then follow `docker-bake.hcl` like every other
job's.

In a CI job, in any image with `curl` and `python3`:

```yaml
include:
  - project: 'hive/common-ci-configuration'
    ref: develop
    file: '/templates/base.gitlab-ci.yml'

test:
  image: registry.gitlab.syncad.com/hive/common-ci-configuration/ci-base-image:...
  script:
    - !reference [.python_test_tools_constraints, script]
    - python3 -m pip install -c "$PYTHON_TEST_TOOLS_CONSTRAINTS" pytest pytest-asyncio pytest-xdist
    - pytest -n auto tests/
```

`.python_test_tools_constraints` downloads
`scripts/python/python-test-tools-constraints.py` and the `registry_auth.py`
it imports (from `COMMON_CI_REF`, default `develop`; standard library only).
The script reads the label of `PYTHON_TEST_TOOLS_IMAGE`
(`python-test-tools:${PYTHON_TEST_TOOLS_TAG}`) from the registry, without
pulling the image, and writes it to `PYTHON_TEST_TOOLS_CONSTRAINTS`
(`$CI_PROJECT_DIR/.python-test-tools-constraints.txt`). It uses the job token
when there is one, anonymous access otherwise, and picks the linux/amd64
image of a multi-platform tag. When the constraints cannot be obtained (the
script cannot be downloaded, the tag is not in the registry, the registry is
unreachable, or the image predates the label) the job fails with
`ERROR: no pip constraints for <image>: <cause>` and nothing is installed
unconstrained. Outside CI, from a checkout of this repository:

```bash
python3 scripts/python/python-test-tools-constraints.py \
  registry.gitlab.syncad.com/hive/common-ci-configuration/python-test-tools:develop constraints.txt
```

A constraint only holds a package that is installed; it does not install it,
so name every tool the job needs. A project whose own dependencies require
another version of a tool fails to resolve: move the project, not the
constraint.

In a Docker build, either write the file with the template in the job that
builds and copy it from the build context, or copy it from the tools image
(this pulls python-test-tools into the build):

```dockerfile
ARG PYTHON_TEST_TOOLS_TAG=develop
FROM registry.gitlab.syncad.com/hive/common-ci-configuration/python-test-tools:${PYTHON_TEST_TOOLS_TAG} AS python-test-tools

FROM registry.gitlab.syncad.com/hive/common-ci-configuration/python_development:3.12-u24.04-1
# from the build context, written by .python_test_tools_constraints:
COPY .python-test-tools-constraints.txt /tmp/python-test-tools-constraints.txt
# or from the image:
# COPY --from=python-test-tools /etc/python-test-tools/constraints.txt /tmp/python-test-tools-constraints.txt
RUN python3 -m pip install -c /tmp/python-test-tools-constraints.txt pytest
```

Both copies are the same file; COPY fails the build when it is missing.

### node-test-tools, node-test-tools-pg and node-test-tools-browser

**Base:** Ubuntu 26.04

**Includes:** node, pnpm, TypeScript, Playwright with the Chromium headless
shell (`PLAYWRIGHT_BROWSERS_PATH=/ms-playwright`). The full Chromium build is
not included in node-test-tools and -pg: headless runs (Playwright's default)
use the shell; a suite that needs the full browser runs in
node-test-tools-browser.

**Which image:** node-test-tools for Node suites (unit tests, Playwright on the
headless shell); node-test-tools-pg when a suite starts its own PostgreSQL
cluster; node-test-tools-browser when it needs the full Chromium (headed runs,
`channel: 'chromium'`) or Lighthouse.

**Preloaded pnpm store:** `/opt/pnpm-store` holds every package of the
`pnpm-config/pnpm-workspace.yaml` catalogs at its catalog version, with its
dependencies, installed from the same `scripts/python/pnpm-catalog-manifest.py`
manifest and the same `PNPM_VERSION` as the emsdk store. The build fails when a
catalog package did not reach the store (an offline reinstall from the
preload's lockfile). `store-dir` comes from the environment
(`npm_config_store_dir`), so it holds for every uid and `HOME`, and the store is
readable and writable by every uid: a project's `pnpm install --frozen-lockfile`
takes what its lockfile shares with the catalogs from the store and adds the
rest. With the catalogs of `NODE_TEST_TOOLS_IMAGE_VERSION` 2 the store is about
755 MB (215 MB gzipped), on top of about 405 MB gzipped for the rest of the
image.

**node-test-tools-pg** adds the PostgreSQL server of the major ccc pins
everywhere (`PSQL_VERSION`, from the PGDG repository, the major of
python-test-tools' psql and the pg18 ci-base images; `PSQL_IMAGE_VERSION` is
only the psql image's own release tag). `initdb`, `pg_ctl` and `postgres` are on
PATH (`/usr/lib/postgresql/<PSQL_VERSION>/bin`), no cluster is created at
install time, and `/var/run/postgresql` is writable by every uid. A suite starts
its own cluster:

```bash
initdb -D "$dir/data" -U postgres --auth=trust
pg_ctl -D "$dir/data" -w -l "$dir/log" -o "-k $dir -c listen_addresses=" start
```

`initdb` refuses a uid without a passwd entry (root must run it as `postgres`;
uid 1000 is `ubuntu`). For any other uid, give it one with nss_wrapper, which
the image ships:

```bash
echo "tests:x:$(id -u):$(id -g)::/tmp:/bin/sh" > /tmp/passwd
echo "tests:x:$(id -g):" > /tmp/group
export LD_PRELOAD=libnss_wrapper.so NSS_WRAPPER_PASSWD=/tmp/passwd NSS_WRAPPER_GROUP=/tmp/group
```

**node-test-tools-browser** adds Playwright's full Chromium (beside the
headless shell, in the same `PLAYWRIGHT_BROWSERS_PATH`, readable by every uid)
and Lighthouse `LIGHTHOUSE_VERSION` (npm prefix `/opt/lighthouse`, its `bin` on
PATH). `CHROME_PATH=/usr/local/bin/chromium`, a link to that Chromium, is where
Lighthouse and chrome-launcher find the browser, so a project needs no script
locating it. A job running as a non-root uid without user namespaces passes
`--chrome-flags="--headless --no-sandbox"` to Lighthouse.

**Layers:** OS, Node/pnpm/TypeScript/Playwright and (in -pg) PostgreSQL or (in
-browser) Chromium and Lighthouse change only with a tool version; the catalog
store is the top layer, copied with `COPY --link` from one build stage, so it is
the same blob in all three images and a catalog change re-downloads only it.

**Tags:** `develop` (moving) and `NODE_TEST_TOOLS_IMAGE_VERSION` from the
default branch, `<commit-sha>` from every build; all three images are built by
`build_node_test_tools_image` (bake group `node-test-tools-images`), which also
runs when the catalogs or the manifest script change. Version `2` adds the
store and the -pg image; the -browser image is published under the same
version tag.

**Used by:** `.npm_test_template`, ccc's `pnpm_catalog_resync` and
`pnpm_catalog_consumer_check`. Intended for running hive Node projects' test
suites directly (AIDEV and CI), so a lockfile change needs no new image.

## Test Runner Images

### haf-app-test-runner

**Base:** python-test-tools (Ubuntu 26.04, Python 3.14), so it carries every
python-test-tools tool (pytest, xdist, asyncio, cov, httpx, tavern, deepdiff,
jsondiff, psql, ...) at the docker-bake.hcl versions

Shared test runner for HAF applications' sync and tavern jobs. Adds JMeter + m2u
(copied from benchmark-test-runner), openjdk 21 (with the `JAVA_TOOL_OPTIONS`
m2u needs), the static Docker CLI with the compose and buildx plugins (from the
official `docker:<DOCKER_VERSION>-cli` image, like docker-builder) and psycopg2 in the
tools venv. `hived` (UID 1000) owns the venv, so jobs can `pip install` their
own test packages next to the tools.

**Tags:** `develop` (moving; the default branch republishes it whenever the
image or a tool version changes), `4.0` (`HAF_APP_TEST_RUNNER_VERSION`) and
`3.1` (`HAF_APP_TEST_RUNNER_PINNED_TAG`). `3.1` is the tag HAF apps pinned
before the rebuild; it is republished with the current image so those pins get
the tools until the repos drop them, after which the tag can be retired.

`templates/haf_app_testing.gitlab-ci.yml` sets `HAF_APP_TEST_RUNNER_IMAGE` to
the `develop` tag (`HAF_APP_TEST_RUNNER_TAG`), and `.haf_app_dind_tavern_tests`
runs in it. A repo that leaves the variable unset follows tool bumps with no
change of its own.

**Used by:** balance_tracker, reputation_tracker, haf_block_explorer.

### benchmark-test-runner

**Base:** Alpine at `ALPINE_VERSION` (docker-bake.hcl)

**Python:** 3.x (Alpine system Python)

JMeter-based benchmark test runner. Also the source of the JMeter/m2u tools
copied into docker-builder and haf-app-test-runner.

**Used by:** Performance testing jobs.

## Runtime Images

### python_runtime

**Base:** ubuntu/python:3.14-26.04_stable (minimal chiseled image)

**Python:** 3.14

Minimal Python 3.14 runtime environment with a bootstrap layer (dpkg, sudo,
PAM, coreutils) installed from the Ubuntu 26.04 archive at build time.

**Current version:** `3.14-u26.04-1`

**Used by:** clive as runtime base image.

### python_development

**Base:** Ubuntu 26.04 (same Dockerfile as python_runtime, `python_dev` target)

**Python:** 3.14

Python development environment with additional tools for testing and development.

**Used by:** clive as testnet base image.

### python (DEPRECATED)

**Base:** Debian (python:3.14.2-slim-bookworm)

**Python:** 3.14.2

Lightweight Python environment with poetry and git.

**Current version:** `3.14.2-1`

**Status:** deprecated. Its historical reason to exist ("api_client_generator
needs an older Python") is obsolete - the generator requires Python >= 3.14 and
runs in ci-base-image. The only remaining consumer is hivesense; the image
will be retired once hivesense migrates.

### python-scripts

**Base:** python_runtime (Ubuntu 26.04, Python 3.14)

Contains Python utilities for CI operations:
- `delete-image.py` - GitLab registry cleanup
- `remove-buildkit-cache.py` - BuildKit cache management

**Used by:** Registry cleanup jobs (via `templates/docker_image_jobs.gitlab-ci.yml`).

## Service Images

### psql

**Base:** Alpine (ghcr.io/alphagov/paas/psql)

PostgreSQL client for database operations in CI jobs.

**Current version:** `14-4`

**Used by:** Jobs that need to run SQL queries or manage PostgreSQL databases.

### postgrest

**Base:** Alpine (postgrest/postgrest)

PostgREST API server for exposing PostgreSQL as REST API.

**Current version:** `v12.0.2`

**Used by:** API testing and HAF API node deployments.

### nginx

**Base:** Alpine (openresty/openresty:alpine)

OpenResty (nginx + Lua) for reverse proxy and API gateway.

**Used by:** Frontend deployments and API proxying; every HAF app's postgrest-rewriter
builds from it (hivemind uses its own OpenResty image).

It ships the Lua module `hive.rpc_form` (`nginx/lualib/hive/rpc_form.lua`), which
forwards a REST GET or HEAD of a PostgREST function as a form-encoded POST. PostgREST
reads a GET query value starting with an operator (`not.`, `eq.`, ...) as a filter,
never as an argument; in a form body every field is an argument. The module moves to
the body exactly the parameters the function declares in its OpenAPI spec, read from
the `rpc_arguments.lua` map `haf-app-tools/python/process_openapi.py` writes beside
`rewrite_rules.conf`, and leaves every other parameter (column filters, `select`,
`order`, `limit`, `offset`, `and`, `or`) in the query string. A function absent from
the map, or a call carrying none of its declared arguments, goes upstream unchanged.
A rewriter uses it as follows (the module's header has the details):

```nginx
http {
    init_by_lua_block {
        rpc_form = require "hive.rpc_form"
        rpc_arguments = dofile(ngx.config.prefix() .. "conf/rpc_arguments.lua")
    }
    server {
        location / {
            include rewrite_rules.conf;
            rewrite_by_lua_block { rpc_form.forward(rpc_arguments) }
            header_filter_by_lua_block { rpc_form.restore_head() }
            proxy_pass http://app-postgrest:3000;
        }
    }
}
```

PostgREST runs a POST to a VOLATILE function READ WRITE, so a function reached this
way must be STABLE (or IMMUTABLE) to stay read-only.

`nginx/tests/run.sh` tests the module (the `nginx_rewriter_test` job): it builds the
image, runs `process_openapi.py` on a fixture API and starts PostgreSQL, PostgREST
and a rewriter in front with docker compose, then runs `nginx/tests` against them.

## Utility Images

### alpine

**Base:** Alpine at `ALPINE_VERSION` (docker-bake.hcl)

Minimal Alpine image mirrored to GitLab registry. Templates select it through
`ALPINE_IMAGE` (`templates/base.gitlab-ci.yml`).

**Used by:** Simple utility jobs, base for other images.

### dockerfile

**Base:** docker/dockerfile

BuildKit frontend for advanced Dockerfile features.

**Current version:** `1.11`

## Python Version Summary

| Image | Python Version | Notes |
|-------|----------------|-------|
| ci-base-image | 3.9-3.14 selectable, default 3.14 | manylinux; source of truth for `PYTHON_IMAGE` |
| ci-base-image-ubuntu | 3.14 (native) | Ubuntu 26.04, for HAF glibc-matched builds |
| haf-app-test-runner | 3.14 | inherits python-test-tools |
| python_runtime | 3.14 | minimal Ubuntu 26.04 runtime, used by clive |
| python_development | 3.14 | Ubuntu 26.04 with dev tools, used by clive |
| python (deprecated) | 3.14.2 | hivesense only |
| python-scripts | 3.14 | CI utilities (registry cleanup), on python_runtime |
| python-test-tools | 3.14 | test/lint tools, on python_development |
| docker-builder | 3.14 | inherits python-test-tools |
| benchmark-test-runner | 3.x | Alpine system Python |

## Version Management

Image versions are defined in `docker-bake.hcl`:

| Variable | Current Value | Description |
|----------|---------------|-------------|
| `CI_BASE_IMAGE_VERSION` | pypa_2_28-pg18-7 | manylinux CI base image |
| `CI_BASE_IMAGE_UBUNTU_VERSION` | ubuntu26.04-pg18-3 | Ubuntu CI base image (HAF) |
| `HAF_APP_TEST_RUNNER_VERSION` | 4.0 | HAF app test runner (also tagged `develop` and `HAF_APP_TEST_RUNNER_PINNED_TAG`) |
| `PYTHON_RUNTIME_VERSION` | 3.14-u26.04-1 | python_runtime / python_development |
| `PYTHON_VERSION` | 3.14.2-1 | python image (deprecated) |
| `EMSCRIPTEN_VERSION` | 5.0.2 | Emscripten SDK version |
| `PSQL_IMAGE_VERSION` | 14-4 | PostgreSQL client version |
| `POSTGREST_VERSION` | v12.0.2 | PostgREST version |
| `ALPINE_VERSION` | 3.21.3 | Alpine base version |
| `DOCKERFILE_IMAGE_VERSION` | 1.11 | Dockerfile frontend version |
| `PYTHON_TEST_TOOLS_IMAGE_VERSION`, `NODE_TEST_TOOLS_IMAGE_VERSION` | 1 | tools images version tags |
| `TEST_TOOLS_MOVING_TAG` | develop | tools images moving tag |
| `PYTEST_VERSION` ... `TYPESCRIPT_VERSION` | see docker-bake.hcl | test/lint tool versions |

### Moving templates to a new image tag

Three templates pin the tag of an image built here: `EMSCRIPTEN_IMAGE_TAG`
(`templates/npm_projects.gitlab-ci.yml`, emsdk), `ALPINE_IMAGE_TAG`
(`templates/base.gitlab-ci.yml`, alpine) and `PYTHON_IMAGE_TAG`
(`templates/python_projects.gitlab-ci.yml`, ci-base-image). Projects that include the templates
from `develop` (beekeeper, hive) pull the pinned tag as soon as the change is
merged, while the tag itself appears only when the develop pipeline's build job
has published it. Moving the template in the same MR as the image leaves those
projects without an image for the length of that build, or for good if the
build fails. So a new tag goes in two MRs:

1. **Image MR:** the image change and the new tag in `docker-bake.hcl`. New
   content always gets a new tag; a published tag never gets new content. The
   template keeps the published tag.
2. **Template MR:** only the template variable, moved to the new tag. Open it
   with the image MR, as a Draft branched from it and marked
   `Depends on !<image MR>`. Merge it after the image MR is merged and the new
   tag is in the registry
   (`docker buildx imagetools inspect registry.gitlab.syncad.com/hive/common-ci-configuration/<image>:<tag>`),
   rebased onto `develop`.

AIDEV workflows follow the same rule: a change that bumps such a tag leaves the
template variable alone, and moving it is a separate issue and MR.
`tests/test_tool_versions_defined_once.py` accepts a template tag that trails
the bake tag and fails one that is ahead of it. The `check_template_image_tags`
job asks the registry for every tag the templates pin
(`scripts/python/check-template-image-tags.py`) and fails the pipeline when one
is missing, so a template MR's pipeline passes only once its tag is
published; retry the job after the image MR's develop pipeline.

## Building Images Locally

```bash
# Build a specific target
docker buildx bake <target>

# Build with custom tag
docker buildx bake <target> --set *.tags=myregistry/myimage:mytag

# Available targets:
# docker-builder, docker-dind, ci-base-image, ci-base-image-ubuntu,
# haf-app-test-runner, emsdk, python, python_runtime, python_development,
# python-scripts, psql, postgrest, nginx, alpine, dockerfile,
# benchmark-test-runner, python-test-tools, node-test-tools
```

Note: `haf-app-test-runner` and `docker-builder` build their python-test-tools
base from the same checkout (a bake `contexts` entry), so they always carry
that commit's tool versions.

## NFS Compatibility

The following Alpine-based images include `util-linux` for proper NFS flock support:
- `docker-dind`

(`docker-builder` is Ubuntu-based now; util-linux is part of its base.)

This is required for cache-manager.sh operations on NFS-mounted cache directories. BusyBox flock (Alpine default) returns "Bad file descriptor" on NFS mounts.
