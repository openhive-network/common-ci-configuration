# Release documentation on GitLab Pages

npm projects publish their generated TypeDoc documentation on the project's
GitLab Pages site, for releases only, with `.npm_release_docs_pages_template`
(`templates/npm_projects.gitlab-ci.yml`). Nothing in this repository writes to a
project wiki any more, and no stored write token is needed.

## The template

```yaml
include:
  - project: 'hive/common-ci-configuration'
    ref: develop
    file:
      - '/templates/npm_projects.gitlab-ci.yml'
      - '/templates/github_pages.gitlab-ci.yml'   # .generate_html_docs_template

generate_html_docs:
  extends: .generate_html_docs_template
  variables:
    PACKAGE_NAME: "@hiveio/workerbee"
    ENTRY_POINT: "src/index.ts"
  needs:
    - job: build
      artifacts: true

release_docs:
  extends: .npm_release_docs_pages_template
  stage: deploy
  needs:
    - job: generate_html_docs
      artifacts: true
```

- **Runs in tag pipelines only** (`rules: - if: $CI_COMMIT_TAG`): never in
  merge-request, branch or hand-off pipelines. A job it `needs:` must run in tag
  pipelines too (`.generate_html_docs_template` runs on protected refs, which
  release tags are).
- **Input:** `RELEASE_DOCS_DIR` (default `${CI_PROJECT_DIR}/docs-output/ts`, the
  output of `.generate_html_docs_template`), HTML with an `index.html` at its
  top. The markdown `dist/docs` that projects generated for the wiki does not
  render on Pages.
- **Output:** the release's docs at `${CI_PAGES_URL}/<tag>/`; the site root
  lists every published release, newest first (`index.html`, from
  `versions.txt`). The job's `gen_doc.env` dotenv exports `GEN_DOC_URL`, the
  release's URL, to later jobs.
- **Identity:** the job deploys with `pages: true`, and downloads and uploads
  with `CI_JOB_TOKEN`; it needs no CI variable. Pages and the package registry
  must be enabled in the project's settings.
- **Runner trust:** it extends `.job-defaults`, so its tags include
  `$RUNNER_TRUST` (`docs/runner-trust.md`).

### Keeping earlier releases

gitlab.syncad.com runs GitLab 19.4 Community Edition (`/api/v4/metadata`:
`"enterprise": false`). Pages parallel deployments (`pages.path_prefix`) are a
Premium feature there, so each deployment replaces the whole site. The template
therefore rebuilds the site on top of the previous one:

1. It goes through the project's other tags, most recently created first, and
   downloads the site each one stored in the project's **generic package
   registry**: package `release-docs`, version `<tag>`, file `public.zip`
   (`GET /projects/:id/packages/generic/release-docs/<tag>/public.zip`, with
   `CI_JOB_TOKEN`). A package is read by name and version, so a release whose
   pipeline failed in another job still counts. This works for private Pages
   sites too, unlike reading the live site.
2. A tag without a package (published before the template stored packages)
   falls back to the `public` artifact of this job in the tag's latest
   successful pipeline (`GET /projects/:id/jobs/artifacts/<tag>/download?job=<name>`).
   A tag with neither (404 at both) is skipped. The first tag that has one
   supplies the site so far (the log names its source: `(package)` or
   `(artifact)`); with none, the release starts the site.
   `CI_JOB_TOKEN` cannot list a project's pipelines or jobs, so nothing else is
   searched: a tag with no package whose pipeline failed is lost to later sites.
3. Any other answer fails the job: it never publishes a site that drops
   earlier releases. Retry it once the API answers.
4. It adds `public/<tag>/` (replacing it when a tag's pipeline is rerun),
   rewrites the index, zips `public/` and uploads it as this release's package
   (`PUT /projects/:id/packages/generic/release-docs/<tag>/public.zip`, with
   `CI_JOB_TOKEN`). A non-2xx answer fails the job, before Pages deploys, so a
   release is never published without the package the next release restores
   from. **The package registry must be enabled** in the project (Settings >
   General > Visibility, project features, permissions > Package registry);
   when it is not, the upload is refused and every release's job fails.
   A rerun uploads another `public.zip` to the same version; GitLab serves
   the newest.
5. Generic package versions must match `\A(\.?[\w+-]+\.?)+\z` (letters,
   digits, `.`, `_`, `+`, `-`; wax and beekeeper tags such as `1.28.10-rc1`
   are valid). A tag that does not is published without a package, with a
   warning, and later releases restore it only from its artifact.

So the job keeps the **same name in every release**, its artifact never expires
(`expire_in: never`; Pages deploys from it, and it is the fallback for tags
without a package), and `resource_group: release-docs-pages` runs one site
update at a time. A release whose job did not publish is missing from later
sites; rerun its job and then the newest release's job to restore it.

The Pages site belongs to the whole project. A project that already publishes
other content on Pages (wax deploys its Python docs there) has to combine both
into one job before adopting the template, or the later deployment replaces the
earlier one.

## README links

`.npm_build_template` replaces the `${GEN_DOC_URL}` placeholder (the variable
`REPLACE_DOC_URL_ENV` names) in `REPLACE_FILE_PATH` with the Pages URL and
writes it to `gen_doc.env`: `${DOC_PAGES_URL}/<tag>/` in a tag pipeline,
`${DOC_PAGES_URL}/` (the release list) otherwise. `DOC_PAGES_URL` defaults to
`CI_PAGES_URL`. The replacement is done by `npm_set_doc_url.sh` in the emsdk
image: emsdk `5.0.2-19` writes Pages URLs, `5.0.2-18` and older still wiki URLs,
so READMEs link to Pages once `EMSCRIPTEN_IMAGE_TAG` has moved to `5.0.2-19`
("Moving templates to a new image tag" in `docs/common-ci-images.md`).

Projects that call `npm_set_doc_url.sh` directly with the old six arguments
(source directory, project URL, ref name, ref protected, placeholder variable,
file) keep working: the script then takes the Pages URL from `CI_PAGES_URL` and
the tag from `CI_COMMIT_TAG`, so it writes the same URL as the template. It
fails only when neither argument #7 nor `CI_PAGES_URL` is set.

## The deprecated `.npm_push_doc_template`

`.npm_push_doc_template` used to commit the generated docs into the project
wiki on every pipeline, with the `WIKI_PUSH_TOKEN` variable. It is now an
alias that only keeps `${DIST_DIR}/docs` as its job's artifact: no wiki clone,
no push, no token. It keeps its rules (none: it runs wherever it ran), so the
`needs: push_to_wiki` of existing deploy jobs still resolves. It goes away once
hive/wax, hive/beekeeper, hive/workerbee and hive/hb-auth have migrated.
Contents already in the wikis stay there.

## Migrating a project

1. Add a job extending `.npm_release_docs_pages_template`, fed by an HTML docs
   job that runs in tag pipelines (see above).
2. Remove the `push_to_wiki` job (the one extending `.npm_push_doc_template`)
   and every `needs:` entry naming it.
3. Delete the project's `WIKI_PUSH_TOKEN` CI variables (and any other
   `*WIKI_PUSH_TOKEN` ones) in Settings > CI/CD > Variables.
4. Keep `REPLACE_DOC_URL_ENV: "GEN_DOC_URL"` on the build job: its README then
   links to the release's Pages docs.
