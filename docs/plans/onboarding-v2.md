# Model onboarding v2: from validated to adopted

Status: phase 1 (intake fields) done and going to `main` with the integration work, for a dry run on `main` (one
embedding and one chat model onboarded end to end). Phases 3 onward start on `feature/onboarding-v2` after it.

## Why

Steps 1 to 3 (request, approval 1, platform evaluation, approval 2) are sound: GitOps, two approvals of record,
separation of duties, automatic intake and pull request. Steps 4 and 5 (telling projects, project adoption) poll once
a day, speak only through GitHub, have no named owner and send no evidence back. At bank scale (many projects,
their own repositories, no platform write access to them) the platform must publish and the projects must pull.

## Gaps found (current design)

| # | Area | Gap |
|---|---|---|
| G1 | Intake | Duplicate check is by gateway name only; the same provider model under another name passes |
| G2 | Intake | An open request for the same model isn't seen (the check reads `main`) |
| G3 | Intake | Checks the model folders in Git, not the live registry (fine while nothing changes APIM by hand) |
| G4 | Intake | "Replaces" is free text; "new capability" is never an explicit choice |
| G5 | Intake | The request doesn't name the project(s) that need the model, so nobody can be told or given access |
| G6 | Step 4 | A new model that replaces nothing is announced to no one but the requester |
| G7 | Step 4 | GitHub issues and labels only; no email or Teams |
| G8 | Step 4 | `model-adoption` polls daily; up to 24 hours between validated and the first notice |
| G9 | Step 4 | Adoption issues aren't assigned or @-mentioned |
| G10 | Step 5 | "Evaluate by" date has no reminder, escalation or enforcement (reminders exist for retirement only) |
| G11 | Step 5 | The project evaluation starts only when the draft is marked ready |
| G12 | Feedback | Project evaluation results don't come back; no view of who tested and adopted a candidate |
| G13 | Release | `agent-dev-release` has no required reviewer |
| G14 | Scale | Draft PRs in project repos assume the platform can write there; with separate repos it can't |
| G15 | Intake | One request form shows every field, about 15 marked "(… only)"; GitHub issue forms can't show or hide fields by an earlier answer (and `required` is enforced only in public repos) |

## Target flow

1. **Intake names the consumers.** Requesting project(s) and an explicit "new capability / replaces" choice.
2. **The platform knows who uses a model from its own gateway**, not from project repos: each project's allowed
   models are in its APIM policy, and the gateway logs show who calls what.
3. **Validated → publish and notify.** A page per validated model on the APIM developer portal (visible to the
   right groups) and an email or Teams notice, sent at validation (event), to the requesting projects and to every
   project allowed or seen calling the replaced model.
4. **Self-service adoption request** in the platform repo (a form, like intake): evaluation-only access granted
   automatically (the capped trial); the project evaluates in its own pipeline and attaches the result; the platform
   then grants production quota.
5. **Adoption status from telemetry**: per project, notified → trialling → adopted → still on old, from gateway
   traffic, on the observability dashboard; model risk sees it. Retiring the old model is gated on it.
6. **Teeth**: reminders before "evaluate by", escalation to the sponsor, evaluating access expires; on the
   retirement date the kill switch (`retired`, 410) is enforced at the gateway whatever is in the project repos.

## Phases

| Phase | Repo | What | Fixes | Impact on the current flow |
|---|---|---|---|---|
| 1 | ai-gateway | Intake form: requesting projects, "new / replaces" choice, duplicate check on the provider model, open-request check; recorded in governance.yaml and the PR summary | G1, G2, G4, G5 | None: old requests without the new fields still pass |
| 2 | both | Project directory on the platform side: use-case onboarding publishes each project's contacts (owner, sponsor, notification address) and allowed models to the gateway (APIM named value), so the platform can target without reading project repos | G14 (prereq for 3–5) | Additive |
| 3 | ai-gateway | "Model validated" event from the deployment: developer portal page per model; email or Teams notice to requesting projects and users of the replaced model; `model-adoption` started on the event (daily run kept as a safety net). Request form split into one template per model source (Foundry catalog, connected endpoint, trained or fine-tuned), each with only its own fields; `intake.py` takes the source from the template; same `model-onboarding` label, so the workflows don't change | G6, G7, G8, G9, G15 | Additive; old-form requests still pass |
| 4 | ai-gateway, agent-deployment | Adoption request form: evaluation-only access automatically; evaluation result attached; production quota on approval. Draft PRs stay for projects that live in agent-deployment | G11, G14 | Replaces the draft-PR-only path for external repos |
| 5 | both | Adoption status per project from gateway telemetry; dashboard panel; retirement gated on adopted or declined | G12 | Additive |
| 6 | both | Reminders and escalation on "evaluate by"; evaluating access expiry; required reviewer on `agent-dev-release` | G10, G13 | Settings plus additive |

## Decisions needed

- Notification channel: email (Logic App or Azure Communication Services) or Teams (webhook), or both.
- Where project contacts come from: project.yaml at onboarding, or an Entra group per project.
- Adoption for projects in their own repos: platform adoption form (proposed) or a reusable workflow they run.

## Microsoft updates to keep in view (golden rule)

- Azure AI Gateway is GA as a standalone service (paid billing from 1 January 2027): compare with the APIM-based
  gateway before 2027 budgets.
- API Center portal: preview, and not available in Southeast Asia, so the catalog stays on the APIM developer portal.
- Multi-turn evaluation and production insights GA; human annotation and rubric evaluators preview: candidates for
  the project evaluation in phase 4.
- Agent optimizer (preview) proposes model changes with human approval: same idea as the adoption proposal; watch.
- Agent 365 FinOps (preview): chargeback for evaluating trials.

## Branches

- `feature/onboarding-v2` in both repos, from `feature/llmops-integration`.
- Each phase on `v2/<topic>`, by pull request into `feature/onboarding-v2`.
- `feature/llmops-integration` is merged into `feature/onboarding-v2` when it moves (for example after #77).
- When tested end to end, `feature/onboarding-v2` goes into `feature/llmops-integration`, then `main`.
