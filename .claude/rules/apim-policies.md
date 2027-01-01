---
paths:
  - "gateway/policy-fragments/**"
  - "gateway/policy-global/**"
  - "gateway/terraform/gateway-policies/**"
---

# APIM policies

- Every section of an API, operation or product policy starts with `<base />`, before any comment: Azure Policy denies
  it otherwise. A fragment file's root element is `<fragment>`.
- Fragments read their inputs from context variables, listed in the comment at the top of each file. `agent-deployment`
  sets them, so renaming one breaks it.
- Some attributes take no policy expression (`quota-by-key calls`, `send-request ignore-error`). See "Policy expressions
  APIM accepts" in `gateway/README.md`.
- A fragment change has no evaluation gate and reaches every project in the environment at once.
- Deploy a new fragment here before any template in `agent-deployment` includes it.
