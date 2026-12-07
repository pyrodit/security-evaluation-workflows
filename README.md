# Pyrodit Security Evaluation workflows

`preflight.yml` checks the two version declarations on a project's approved
Connections. It does not launch a Scan, call a model, or publish a merge gate.
This repository is the only source of the reusable workflow.

## Call from a private repository

Once the reusable workflow is published, set `PYRODIT_EVALUATION_TENANT_ID` and
`PYRODIT_EVALUATION_PROJECT_ID` as repository variables. Put the bound service
account's Hub key (with `product:evaluation:start`) in
`PYRODIT_EVALUATION_HUB_KEY`, a repository secret. Use the **same full commit SHA**
in the caller and the Hub's trusted workflow setting. A private caller can be in
a personal account; it needs [access to public reusable workflows][access].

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

For a same-repository PR, the GitHub-hosted job binds the PR event to the
[OIDC audience][oidc], then makes one read-only POST to the fixed Security
preflight endpoint. It does not check out the caller's code. A successful job
shows the check ID and both commit SHAs in the job summary for correlation
with the Security audit record. Failed requests are not retried. Credential
validation may report lengths but never credential values.

Fork PRs make **no call** even if a repository changes its default
[fork policy][forks]. If GitHub starts the job, it records `no call (fork PR)`
without secrets or OIDC permission. If GitHub does not start a private fork's
workflow, there is no job summary or request. Do not use `pull_request_target`
or enable secret forwarding to make a fork run.

## Local tests

The workflow uses Python's standard library. Run the tests with Python 3.11 or
later. They load the actual workflow script and use synthetic events and HTTP
responses; they make no network calls.

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m unittest discover -s tests -v
```

[access]: https://docs.github.com/en/actions/reference/workflows-and-actions/reusing-workflow-configurations#access-to-reusable-workflows
[oidc]: https://docs.github.com/en/actions/reference/security/oidc#methods-for-requesting-the-oidc-token
[forks]: https://docs.github.com/en/actions/reference/workflows-and-actions/events-that-trigger-workflows#pull_request
