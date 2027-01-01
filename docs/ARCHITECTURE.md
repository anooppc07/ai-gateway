# Architecture

A map of this repository, so you don't have to explore it. `README.md` and `gateway/README.md` hold the detail.

## Folders

| Path | What it is |
|---|---|
| `gateway/foundry-accounts/<account>/` | a hosting account (`account.yaml`) and its models, one folder per model |
| `gateway/model-evals/` | evaluation packs, one per candidate model; `templates/` per model type; judge calibration |
| `gateway/policy-fragments/`, `gateway/policy-global/` | shared APIM policy: one fragment per file, and the all-APIs policy |
| `gateway/terraform/platform-deployment/` | stack for models: deployment, APIM backend, registry entry, kill switch, catalog |
| `gateway/terraform/gateway-policies/` | stack for the shared policy: fragments, global kill switch, named values |
| `gateway/pipeline.yaml`, `gateway/lifecycle.yaml` | pipeline rules; judge model and retirement notice periods |
| `gateway/scripts/` | smoke test, Developer Portal publishing, environment settings |
| `gateway/sandbox/`, `gateway/test-setup/` | platform set-up run by a person, not by the pipelines |
| `scripts/` | request, approval, evaluation, records and retirement logic |
| `.github/workflows/` | pipelines; files starting with `_` are reusable units |

A model folder holds `model.yaml` (version, capacity, guardrail), `governance.yaml` (tier, lifecycle state),
`docs.md` (model card), `tests.yaml`, and optionally `deployments/<name>.yaml` (a project's own capacity).

## Entry points

| Workflow | Starts on | Does | Main script |
|---|---|---|---|
| `ci` | pull request, merge | offline checks | `pipeline_config.py` |
| `model-pipeline` | request issue, merge of its pull request, by hand | parent of the request stages | |
| `model-intake`, `deployment-intake` | called by the parent | check the request, write files, open the pull request | `intake.py`, `deployment_request.py` |
| `stage-approval`, `stage-deployment` | called by the parent, after the merge | record the approval; deploy or hand over | |
| `model-platform-deployment` | merge, tag `v*`, by hand | deploy models (`_models.yml`) | `release_plan.py`, `record.py` |
| `gateway-policy-deployment` | merge, tag `v*`, by hand | deploy the shared policy (`_policies.yml`) | `release_plan.py` |
| `model-evaluation` | after a model deployment, by hand | score candidate against baseline, propose validation | `model_eval.py` |
| `model-judge-change` | pull request | calibrate a new judge | `model_eval.py` |
| `model-lifecycle-check` | daily | find versions the provider will retire | `lifecycle_check.py` |
| `model-retirement` | by hand (notice), daily (due) | propose retiring, then retired | `retirement.py` |
| `deployment-verify` | `/applied` comment, by hand | verify a manual apply | |
| `model-intake-decision` | review or close of a request's pull request | report the decision on the issue | |
| `separation-of-duties` | pull request | independent approval check | `approval_check.py` |

`onboarding_status.py` keeps the status comment and label on the request issue.

## Data flow

**From request to validated model**

```
issue (label intake)
  -> intake writes files on intake/<issue>-<model> or deploy/<issue>-<name>, opens a pull request
  -> code owners approve, merge
  -> Terraform applies to dev -> smoke test -> decision record (immutable storage)
  -> model-evaluation scores candidate and baseline with the same judge
  -> on a pass: pull request sets lifecycle.state to validated -> model risk approves
  -> registry shows validated -> agent-deployment proposes adoption to its projects
```

Same model and version already on the platform: the request becomes the project's own deployment
(`deploy/<issue>-<name>`) and inherits the model's validation.

**Lifecycle states:** `onboarded`, `evaluated`, `validated`, `retiring`, `retired`.

**At run time**

```
agent -> project model API in APIM -> caller check -> kill switches and token limit -> content safety -> model deployment
```

The project APIs belong to `agent-deployment`; the fragments they include belong here. What the gateway serves (APIM
named values `model-meta-<model>`, `ks-model-<model>`) is the only interface between the two repositories.

## What a merge deploys

| Changed | Pipeline |
|---|---|
| `gateway/foundry-accounts/`, `gateway/terraform/platform-deployment/` | `model-platform-deployment` |
| `gateway/policy-fragments/`, `gateway/policy-global/`, `gateway/terraform/gateway-policies/` | `gateway-policy-deployment` |
| anything else | nothing |

Tags `v*` go on to uat and prd after approval, for the stages in the repository variable `PLATFORM_ENVIRONMENTS`.

## Build and test

The offline checks are in `CLAUDE.md`. To try a request without GitHub:

```bash
ISSUE_BODY="$(cat request.md)" python scripts/intake.py check
ISSUE_BODY="$(cat request.md)" python scripts/deployment_request.py kind     # new model, or a project's deployment
```

Plans and smoke tests against Azure need the environment's GitHub variables: `README.md`, "Run locally".
