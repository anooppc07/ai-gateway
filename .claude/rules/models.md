---
paths:
  - "gateway/foundry-accounts/**"
  - "gateway/model-evals/**"
  - "gateway/lifecycle.yaml"
  - "gateway/terraform/platform-deployment/**"
  - "scripts/model_eval.py"
  - "scripts/retirement.py"
  - "scripts/lifecycle_*.py"
  - "scripts/record.py"
---

# Models, evaluation and retirement

- `governance.yaml` and the evaluation packs are owned by model risk, the other model files by the AI platform.
- `account.yaml` binds a hosting account to one environment.
- An evaluation pack is `gateway/model-evals/<candidate>.yaml`, written from `templates/<type>.yaml`. The judge and the
  retirement notice periods are in `gateway/lifecycle.yaml`.
- An apply never overwrites a kill switch's value, except `retired`, which Terraform holds.
- `record.py` writes a decision record only after the apply and the smoke test succeed.
