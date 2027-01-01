# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Platform repository of the AI gateway: one Azure API Management (APIM) instance per environment, the Foundry accounts
that host models, the shared gateway policy, and the model lifecycle (request, approval, evaluation, validation,
retirement). Use cases and agents live in the separate `agent-deployment` repository. `README.md` and
`gateway/README.md` are the reference; read the matching section before changing a pipeline or a policy.

## Commands

CI (`.github/workflows/ci.yml`) runs these, with Python 3.12 and Terraform 1.14.9. None needs Azure.

```bash
pip install -r scripts/requirements.txt
python -m compileall -q gateway/scripts scripts
python scripts/pipeline_config.py check              # rules in gateway/pipeline.yaml

# each stack: gateway/terraform/gateway-policies, gateway/terraform/platform-deployment
S=gateway/terraform/platform-deployment
terraform -chdir=$S fmt -check -diff -recursive
terraform -chdir=$S init -backend=false -input=false
terraform -chdir=$S validate
terraform -chdir=$S test                                       # mocked plan tests
terraform -chdir=$S test -filter=tests/dedicated.tftest.hcl    # one test file
```

There are no Python unit tests. Try the request scripts offline by passing the issue text:
`ISSUE_BODY="$(cat request.md)" python scripts/intake.py check`, or `python scripts/deployment_request.py kind`.

`python scripts/release_plan.py dev --base HEAD~1` shows which deployments a commit would start. Plans and smoke tests
against Azure need the environment's GitHub variables (README, "Run locally").

## Architecture

**A merge to `main` deploys to dev**, by path:

| Changed | Pipeline |
|---|---|
| `gateway/policy-fragments/`, `gateway/policy-global/`, `gateway/terraform/gateway-policies/` | `gateway-policy-deployment` |
| `gateway/foundry-accounts/`, `gateway/terraform/platform-deployment/` | `model-platform-deployment` |

Tags `v*` promote to uat and prd after approval, only for stages in the repository variable `PLATFORM_ENVIRONMENTS`.
Files starting with `_` in `.github/workflows/` are the reusable units.

**Model request flow.** `model-pipeline.yml` is the parent; its header comment describes the stages and entry points. An
issue with the label `intake` becomes a pull request written by the bot:

- Model not on the platform, or another version of it: `model-intake.yml` and `intake.py` write a model folder on
  `intake/<issue>-<model>`.
- Same model and version: `deployment-intake.yml` and `deployment_request.py` write the project's own deployment
  (`models/<model>/deployments/<name>.yaml`) on `deploy/<issue>-<name>`.

After the merge come `stage-approval.yml` (records who approved) and `stage-deployment.yml`. `gateway/pipeline.yaml`
switches `pipeline: staged | classic` and `apply_mode: AUTO | MANUAL`.

**A model is a folder**, `gateway/foundry-accounts/<account>/models/<model>/`. Terraform turns it into the deployment,
APIM backend, registry entry (`model-meta-<model>`) and kill switch (`ks-model-<model>`). `account.yaml` binds the
hosting account to one environment. `governance.yaml` is owned by model risk, the other files by the AI platform.

**Lifecycle state** is `lifecycle.state` in `governance.yaml`: `onboarded`, `evaluated`, `validated`, `retiring`,
`retired`. Only a merged pull request changes it: `model_eval.py` and `retirement.py` propose the change, they never
apply it. Terraform is the only writer of the registry.

**Evaluation** compares a candidate with its baseline using the pack `gateway/model-evals/<candidate>.yaml`, written
from `gateway/model-evals/templates/`. The judge and the retirement notice periods are in `gateway/lifecycle.yaml`.

**Decision records.** `record.py` writes to immutable storage only after the apply and the smoke test succeed.

**Contract with `agent-deployment`.** It reads the registry, policy fragments and named values from APIM, never these
files. Renaming a fragment, a named value or a context variable breaks it. Deploy a new fragment before any template
there includes it.

## Rules that are easy to break

- Every section of an API, operation or product policy starts with `<base />`, before any comment: Azure Policy denies
  it otherwise. A fragment file's root element is `<fragment>`.
- Some APIM attributes take no policy expression (`quota-by-key calls`, `send-request ignore-error`). See "Policy
  expressions APIM accepts" in `gateway/README.md`.
- A fragment change has no evaluation gate and reaches every project in the environment at once.
- An apply never overwrites a kill switch's value, except `retired`, which Terraform holds.
- `separation-of-duties` (`scripts/approval_check.py`) reads the requester from the branch name, so keep the `intake/`
  and `deploy/` patterns. It reads its rules from the base branch.
- Pull requests opened with the workflow token don't trigger `pull_request` runs, so the intake starts `ci` itself.
- The issue forms in `.github/ISSUE_TEMPLATE/` are generated. Edit `scripts/forms/labels.yml`, then run
  `python scripts/forms/build_forms.py scripts/forms/labels.yml .github/ISSUE_TEMPLATE`. `intake.py` parses the
  question labels, so change both together.
- In this repository dev is the sandbox account `aif-sbx-models-8xz29`. The dev resource names in the README tables
  are another environment's; trust `account.yaml` and the GitHub variables.
