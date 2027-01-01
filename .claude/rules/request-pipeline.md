---
paths:
  - ".github/**"
  - "gateway/pipeline.yaml"
  - "scripts/intake.py"
  - "scripts/deployment_request.py"
  - "scripts/approval_check.py"
  - "scripts/onboarding_status.py"
  - "scripts/pipeline_config.py"
  - "scripts/forms/**"
---

# Request pipeline and workflows

- The header comment of `model-pipeline.yml` describes the stages and entry points. `gateway/pipeline.yaml` switches
  `pipeline: staged | classic` and `apply_mode: AUTO | MANUAL`.
- `approval_check.py` reads the requester from the branch name, so keep the `intake/<issue>-` and `deploy/<issue>-`
  patterns. It reads its rules from the base branch.
- Pull requests opened with the workflow token don't trigger `pull_request` runs, so the intake starts `ci` itself.
- The issue forms in `.github/ISSUE_TEMPLATE/` are generated. Edit `scripts/forms/labels.yml`, then run
  `python scripts/forms/build_forms.py scripts/forms/labels.yml .github/ISSUE_TEMPLATE`. `intake.py` parses the
  question labels, so change both together.
