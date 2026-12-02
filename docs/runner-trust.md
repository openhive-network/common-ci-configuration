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

## Where the value comes from

- **Protected refs: the instance variable.** A protected instance-level CI/CD
  variable `RUNNER_TRUST=trusted` (Admin Area > CI/CD > Variables) reaches every
  pipeline of a protected branch or protected tag in every project. Instance
  variables take precedence over every variable set in the CI files, the global
  default and workflow-rule `variables:` included. Because the variable is
  protected, pipelines of unprotected refs never see it.
- **Unprotected refs: the template default.** `base.gitlab-ci.yml` sets
  `RUNNER_TRUST: "untrusted"` globally. Templates with trust-tagged jobs that do
  not include it (`github_pages`, `haf_data_preparation`, `hived_image`,
  `verify_submodule_ref`) set the same default.

So a project routes correctly whether or not its `workflow:` uses
`.runner_trust_rules`: its protected jobs run on the trusted runners, the others
on the untrusted ones.

**Admin-managed prerequisite.** Protected refs depend on the instance variable.
It is managed by the GitLab admins, outside this repository, and cannot be read
without admin rights. If it is deleted, protected jobs fall back to the
`untrusted` default and run on untrusted runners with access to protected
variables, unless the project's `workflow:` uses `.runner_trust_rules`. If it
is unprotected, unprotected jobs get `trusted` and stay pending. Project and group CI/CD variables and variables
given when starting a pipeline take precedence over instance variables, so they
must not set `RUNNER_TRUST` (step 4 below).

## What a project does

1. **Workflow rules (optional).** `templates/base.gitlab-ci.yml` ships
   `.runner_trust_rules`, which sets `RUNNER_TRUST` from
   `$CI_COMMIT_REF_PROTECTED`. With the defaults above it is not required: it
   sets the same values the instance variable and the template default give.
   Projects that use it keep it. An included file's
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
   (see `.gitlab-ci.yml`). A positive rule may leave the variable unset (the
   pipeline keeps the default) or set it: `trusted` freely, `untrusted` only
   when its `if` requires `$CI_COMMIT_REF_PROTECTED != "true"` (without `||`).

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
   own config. Its jobs need `$RUNNER_TRUST` in their tags, and the config needs
   the global default (by including `base.gitlab-ci.yml` or one of the templates
   above); `.runner_trust_rules` in its `workflow:` is optional, as above.

4. **Do not set `RUNNER_TRUST` elsewhere.** Project or group CI/CD variables and
   variables given when starting a pipeline override the instance variable. A
   pipeline started on a protected ref with `RUNNER_TRUST=untrusted` would run
   its protected jobs on untrusted runners. Job `variables:` override the global
   default and the workflow's value on unprotected refs. A project must not set
   its own global `RUNNER_TRUST` other than `untrusted`: `trusted` would leave its
   unprotected jobs pending, since no runner is both `trusted` and open to
   unprotected refs.

**Exempt:** the `hs-denser` web-app deployment jobs (`.webapp_deploy_template`,
`.webapp_stop_template` in `npm_projects.gitlab-ci.yml`) run on a runner outside
the hive-builder pools and carry no trust tag.

## Why the default is `untrusted`

The default was `trusted` before the instance variable existed. That kept
protected jobs of projects without `.runner_trust_rules` off the untrusted
runners, but left every unprotected job of those projects pending forever. The
instance variable now supplies `trusted` on protected refs, so the template
default only decides unprotected refs, where `untrusted` is the one pool that
can run them.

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
value other than `untrusted`, and a job that sets the variable at all.

## Checking a project

`scripts/python/check-runner-trust.py` reads a project's merged config at a ref
through GitLab's ci/lint API (`include_merged_yaml`, with includes, `extends` and
`!reference` resolved). It reports:

- every job whose effective tags lack `$RUNNER_TRUST`, except trigger jobs and
  `hs-denser` jobs;
- every job that sets `RUNNER_TRUST`;
- a global value other than `untrusted`;
- a workflow rule that sets a value other than `trusted` without requiring an
  unprotected ref.

It does not report workflow rules that leave the variable unset, nor a
`workflow:` without `.runner_trust_rules`: such pipelines keep the defaults
above. It cannot see the instance variable, so it does not check that it exists.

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
