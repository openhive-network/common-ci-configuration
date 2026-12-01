# Runner trust routing

Jobs of a protected ref (a protected branch or tag) run only on the `trusted`
runner pool (hive-builder-8). All other jobs, including merge request pipelines,
run only on the `untrusted` pool. Protected jobs see protected variables, so they
must not land on a host that any merge request job can take over. Untrusted jobs
must not land on the trusted host or write its cache.

The runner tags `public-runner-docker`, `data-cache-storage`, `fast`, ... match
both pools. The pool is selected by one more tag, `$RUNNER_TRUST`, whose value
is `trusted` or `untrusted`. The trusted runners are `ref_protected`, so GitLab
never gives them a job from an unprotected ref. The tag keeps protected jobs off
the untrusted runners.

## What a project does

1. **Workflow rules.** `templates/base.gitlab-ci.yml` ships `.runner_trust_rules`,
   which sets `RUNNER_TRUST` from `$CI_COMMIT_REF_PROTECTED`. An included file's
   `workflow:` is replaced by the project's own, so a project with its own
   `workflow:` adds the block itself. GitLab starts the pipeline on the
   first matching rule, so the block comes **last**, after the project's
   `when: never` exclusions, and it lets through every pipeline those exclusions
   did not stop:

   ```yaml
   workflow:
     rules:
       - if: $CI_PIPELINE_SOURCE == "merge_request_event"
         when: never
       - !reference [.runner_trust_rules, rules]
   ```

   Turn a narrower positive rule into an exclusion of its complement. For
   example, ccc's branch and tag pipelines only become
   `if: $CI_COMMIT_TAG == null && $CI_COMMIT_BRANCH == null` with `when: never`
   (see `.gitlab-ci.yml`). A rule that must stay positive sets the variable
   itself: `trusted` freely, `untrusted` only when its `if` requires
   `$CI_COMMIT_REF_PROTECTED != "true"` (without `||`).

   A project without its own `workflow:` can use the same block as its whole
   `workflow: rules:`.

2. **Job tags.** Every job that runs on the hive-builder runners has
   `$RUNNER_TRUST` in its tags. The templates' tags already include it, and so do
   those of `.job-defaults`. `tags:` replaces the inherited list and does not
   merge with it, so a job that sets its own `tags:` must list `$RUNNER_TRUST` again:

   ```yaml
   my_job:
     extends: .job-defaults
     tags:
       - data-cache-storage
       - $RUNNER_TRUST
   ```

3. **Child and trigger pipelines.** A child or downstream pipeline evaluates its
   own `workflow:`. Its config needs `.runner_trust_rules` too, and its jobs need
   `$RUNNER_TRUST` in their tags.

4. **Do not set `RUNNER_TRUST` elsewhere.** Job `variables:`, project or group
   CI/CD variables and variables given when starting a pipeline all override the
   workflow's value. A pipeline started on a protected ref with
   `RUNNER_TRUST=untrusted` would run its protected jobs on untrusted runners.

**Exempt:** the `hs-denser` web-app deployment jobs (`.webapp_deploy_template`,
`.webapp_stop_template` in `npm_projects.gitlab-ci.yml`) run on a runner outside
the hive-builder pools and carry no trust tag.

## Fail-safe default

`base.gitlab-ci.yml` sets `RUNNER_TRUST: "trusted"` globally. Templates with
trust-tagged jobs that do not include it (`github_pages`, `haf_data_preparation`,
`hived_image`, `verify_submodule_ref`) set the same default. The workflow rules
override it. A pipeline that no rule of `.runner_trust_rules` started keeps the
default:

- on a protected ref, its jobs run on the trusted runners;
- on an unprotected ref, its jobs stay pending: no runner is both `trusted` and
  open to unprotected refs.

So a project that includes the templates but has not adopted the workflow block
never runs a protected job on an untrusted runner. Its unprotected pipelines
stay pending until it adopts the block.

### What GitLab does with an unset or empty tag

GitLab expands the variables in a job's tags with `ExpandVariables.expand_existing`
(`Gitlab::Ci::Pipeline::Seed::Build#evaluate_runner_tags`). It then drops blank
tags when it stores the list (`Gitlab::Ci::Tags::TagList#clean!` rejects blank
entries). Read from GitLab's source on 2026-12-01:

- **Undefined variable:** the tag stays literally `$RUNNER_TRUST`. No runner has
  that tag, so the job stays pending. This is safe.
- **Variable defined as empty:** the tag expands to `""` and is **dropped**. The
  job then needs only its other tags, which every pool has, so a protected job
  could run on an untrusted runner. This is a leak.

Never define `RUNNER_TRUST` as empty. `check-runner-trust.py` reports a global
value other than `trusted`, and a job that sets the variable at all.

## Checking a project

`scripts/python/check-runner-trust.py` reads a project's merged config at a ref
through GitLab's ci/lint API (`include_merged_yaml`, with includes, `extends` and
`!reference` resolved). It reports:

- every job whose effective tags lack `$RUNNER_TRUST`, except trigger jobs and
  `hs-denser` jobs;
- every job that sets `RUNNER_TRUST`;
- a global value other than `trusted`;
- workflow rules that never set the variable;
- a workflow rule that starts a pipeline without setting it;
- a rule that sets `untrusted` without requiring an unprotected ref.

```bash
GITLAB_TOKEN=<token that can read the project> \
  python3 scripts/python/check-runner-trust.py hive/balance_tracker develop
# or, on a merged config saved from the API:
python3 scripts/python/check-runner-trust.py --merged-yaml merged.yml
```

It exits 0 when it finds nothing, 1 on any finding, and 2 when the config cannot
be read or GitLab reports it invalid. `CI_SERVER_URL` overrides the default
server `https://gitlab.syncad.com`. `tests/test_runner_trust.py` runs the same
checks on this repository's config without GitLab access. It also checks that
every template `tags:` list includes `$RUNNER_TRUST`.

The cache scripts are unchanged. Which cache sits behind `/nfs/ci-cache` is
decided by each runner's configuration.
