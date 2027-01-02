# gpt-5.1

Judge model for evaluations on the platform. Not for agents: it scores other models' and agents' answers.

| | |
|---|---|
| Gateway model name | `gpt-5.1` |
| Used by | Platform evaluation (B against A) and project evaluations, as the judge set in `gateway/lifecycle.yaml` |
| API | Chat Completions |
| Version | 2025-11-13, pinned (no automatic upgrade) |
| Content safety | Microsoft default guardrail on the deployment; at the gateway, harm categories apply and Prompt Shields is off (`purpose: judge`) |
