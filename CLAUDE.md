# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

Platform repository of the AI gateway: API Management (APIM), model hosting, shared gateway policy and the model
lifecycle. Use cases and agents live in the separate `agent-deployment` repository.

Read `docs/ARCHITECTURE.md` before exploring files. `README.md` is long: find the heading, then read only that section.
Rules for a folder are in `.claude/rules/` and load when you open a matching file.

## Commands

CI runs these with Python 3.12 and Terraform 1.14.9. None needs Azure. There are no Python unit tests.

```bash
pip install -r scripts/requirements.txt
python -m compileall -q gateway/scripts scripts
python scripts/pipeline_config.py check

S=gateway/terraform/platform-deployment      # and gateway/terraform/gateway-policies
terraform -chdir=$S fmt -check -diff -recursive
terraform -chdir=$S init -backend=false -input=false
terraform -chdir=$S validate
terraform -chdir=$S test                     # one file: -filter=tests/plan.tftest.hcl
```

## Invariants

- A merge to `main` deploys to dev. `python scripts/release_plan.py dev --base HEAD~1` shows what a commit would deploy.
- A model's lifecycle state changes only through a merged pull request. Scripts propose it, never apply it.
- Terraform is the only writer of the model registry in APIM.
- `agent-deployment` reads the registry, policy fragments and named values from APIM. Renaming one breaks it.
- Whoever asks for a change can't approve it (`scripts/approval_check.py`, required check `separation-of-duties`).
- In this repository dev is the sandbox account `aif-sbx-models-8xz29`. The README tables name another environment's
  resources; trust `account.yaml` and the GitHub variables.
