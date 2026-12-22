# Pyrodit Security Evaluation workflows

`preflight.yml` looks at a pull request of your repository and at the two deployments
of a Security project, one for the base and one for the head commit. By default it only
compares the version both of them declare: nothing is measured and no model is called.
With one more line it measures the quality of both versions (see below).

This repository is the only source of the reusable workflow and of the client it
installs. The client also works in any other CI and with your own installation of
Security: every [release][releases] has its readme beside it.

## Call from a private repository

Set `PYRODIT_EVALUATION_TENANT_ID` and `PYRODIT_EVALUATION_PROJECT_ID` as repository
variables. Put the bound service account's Hub key (with `product:evaluation:start`) in
`PYRODIT_EVALUATION_HUB_KEY`, a repository secret. Use the **same full commit SHA** in
the caller and the Hub's trusted workflow setting. A private caller can be in a personal
account; it needs [access to public reusable workflows][access].

```yaml
name: Pyrodit Evaluation preflight
on:
  pull_request:
    types: [opened, synchronize, reopened]

permissions: {}

jobs:
  pyrodit-preflight:
    permissions:
      id-token: write
    uses: pyrodit/security-evaluation-workflows/.github/workflows/preflight.yml@<FULL_RELEASE_SHA>
    with:
      tenant_id: ${{ vars.PYRODIT_EVALUATION_TENANT_ID }}
      project_id: ${{ vars.PYRODIT_EVALUATION_PROJECT_ID }}
    secrets:
      hub_machine_key: ${{ secrets.PYRODIT_EVALUATION_HUB_KEY }}
```

Both deployments have to report their commit before this job asks. If a job of the same
workflow deploys the head commit, add `needs: <that job>`.

The job installs the pinned client into an environment of its own and never checks out
your code. The client takes the pull request from the runner's event, asks GitHub for
one identity token bound to this tenant, project and event ([OIDC audience][oidc]) and
sends one request to Security.

The job summary shows the check ID and both commit SHAs, to find the request in the
Security audit record. A failure shows a code, the side it is about, the check ID and
what to do next. A refused request is not repeated, because its token works once:
re-run the job when the cause is gone. The length of a credential may be reported, its
value never.

Fork PRs make **no call** even if a repository changes its default
[fork policy][forks]. If GitHub starts the job, it records `no call (fork PR)`
without secrets or OIDC permission. If GitHub does not start a private fork's
workflow, there is no job summary or request. Do not use `pull_request_target`
or enable secret forwarding to make a fork run.

## Optional quality report

The project needs two approved, version-reporting targets, a GitHub binding and an
evaluation budget. The bound account needs both `product:evaluation:start` and
`product:dataset:read`. Add **one line** under the caller's existing `with:`:

```yaml
      measure: true
```

The job then sends a measurement request **instead of** a check, waits up to five
minutes for the result and writes the report into the job summary: the check ID, both SHAs, the outcome
counts with masked references, and the side and cause of a missing verdict. It never
shows model text.

A new pair of commits reserves two run units. Re-running the job finds the same pair and
costs nothing, unless the binding, an approval, a Connection, the policy or the
published questions were renewed in between: then the same commits are measured again.
Stopping the job or running out of time does not stop the measurement.

A regression is reported, not a merge veto. A question without a verdict fails the job,
and so does a request that Security refuses.

Commit `c2e7126` and older ones install client 0.3.1, which cannot read the receipts of
today's Security. Their default check works. For `measure: true` use a newer commit.

## Publish a client

1. Take the wheel from the artifact `evaluation-cli-<sha>` of Security's CI, or build it
   from the same commit. Both have the SHA-256 that this CI prints.
2. Create the release `cli-v<VERSION>` of this repository with the wheel, its readme and
   the SHA-256. Do not ship the server or the general SDK.
3. Change version and SHA-256 in `preflight.yml`. The tests of the pull request install
   the release on the runner the packages are pinned for.
4. After the merge, give the full commit SHA to the Hub's trusted workflow setting, then
   to the callers.

If the file is missing or has other bytes, the job stops before it asks for an identity
token.

## Local tests

The tests run the shell blocks of the workflow with stand-ins for Python and the client.
They make no network calls. The client is tested where it is built.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m unittest discover -s tests -v
```

[releases]: https://github.com/pyrodit/security-evaluation-workflows/releases
[access]: https://docs.github.com/en/actions/reference/workflows-and-actions/reusing-workflow-configurations#access-to-reusable-workflows
[oidc]: https://docs.github.com/en/actions/reference/security/oidc#methods-for-requesting-the-oidc-token
[forks]: https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#pull_request
