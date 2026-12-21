"""Onboarding status on the request issue: one comment, kept up to date at each stage, and one stage label, so the
requester and the approvers (who follow the issue) are told when the model is deployed, evaluated, ready for
approval 2, validated, or when its evaluation failed.

  onboarding_status.py set <issue> <stage> [<details>] [<link>]
  onboarding_status.py model <model> <stage> [<details>] [<link>]     the issue from the model's governance.yaml
  onboarding_status.py from-records <records_dir> <environment> <run_url>
                                                                      after a deployment: the decision records say
                                                                      which models were onboarded or validated

Stages: approved, deployed, evaluating, evaluated, evidence, failed, validated. The comment keeps each stage's time,
details and link in a hidden block, so each workflow updates only its own stage. GH_TOKEN and GITHUB_REPOSITORY are
read from the environment (gh CLI).
"""
import datetime
import glob
import json
import os
import re
import subprocess
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
MARK = "<!-- onboarding-status -->"
STEPS = [  # (stage, title)
    ("approved", "Approval 1: request approved"),
    ("deployed", "Deployed for evaluation"),
    ("evaluating", "Platform evaluation"),
    ("evidence", "Evidence ready for approval 2"),
    ("validated", "Approval 2: validated, available for project evaluation"),
]
LABELS = {  # stage -> (label, colour, description)
    "approved": ("onboarding:approved", "0e8a16", "Approval 1 given. Next: deployment and evaluation"),
    "deployed": ("onboarding:deployed", "1d76db", "Deployed for evaluation. Next: the platform evaluation"),
    "evaluating": ("onboarding:evaluating", "1d76db", "The platform evaluation is running"),
    "evidence": ("onboarding:awaiting-validation", "fbca04", "Evaluation passed. Next: approval 2 on the evidence pull request"),
    "failed": ("onboarding:evaluation-failed", "b60205", "The platform evaluation failed: no validation is proposed"),
    "validated": ("onboarding:validated", "0e8a16", "Validated: available for project evaluation"),
}
NEXT = {
    "approved": "The model is deployed for evaluation (by the platform, or by the deployment team when apply_mode is MANUAL).",
    "deployed": "The platform evaluation runs next.",
    "evaluating": "When the evaluation passes, an evidence pull request opens for approval 2.",
    "evidence": "Model risk reviews the evidence pull request: approving it makes the model validated.",
    "failed": "No validation is proposed. Read the run, then change the request or the evaluation pack (a reviewed pull request) and re-run the evaluation.",
    "validated": "Projects can add the model and evaluate their agents on it. This request is complete.",
}


def gh(*args, data=None):
    r = subprocess.run(["gh", *args], input=data, capture_output=True, text=True)
    if r.returncode:
        raise SystemExit(f"gh {' '.join(args[:3])}: {r.stderr.strip()[:300]}")
    return r.stdout


def repo():
    return os.environ["GITHUB_REPOSITORY"]


def find_comment(issue):
    out = gh("api", f"repos/{repo()}/issues/{issue}/comments", "--paginate",
             "--jq", f'.[] | select(.body | startswith("{MARK}")) | {{id, body}}')
    for line in out.splitlines():
        line = line.strip()
        if line:
            return json.loads(line)
    return None


def state_of(body):
    m = re.search(r"<!-- state: (\{.*?\}) -->", body or "", re.S)
    return json.loads(m.group(1)) if m else {}


def render(model, st):
    rows = []
    current = st.get("_current")
    for stage, title in STEPS:
        s = st.get(stage)
        if stage == "evaluating" and st.get("failed") and current == "failed":
            s, mark = st["failed"], "❌ failed"
        elif s and s.get("done"):
            mark = "✅"
        elif s:
            mark = "⏳ in progress"
        else:
            mark = "⬜"
        when = (s or {}).get("at", "")
        details = (s or {}).get("details", "")
        link = (s or {}).get("link")
        linked = f"[link]({link})" if link else ""
        rows.append(f"| {title} | {mark} | {when} | {' '.join(x for x in (details, linked) if x)} |")
    return (f"{MARK}\n### Onboarding status: `{model}`\n\n| Step | Status | When (UTC) | Details |\n|---|---|---|---|\n"
            + "\n".join(rows) + f"\n\n**Next:** {NEXT.get(current, '')}\n\n"
            f"<sub>Kept up to date by the platform pipeline. Each stage also posts a short comment, which notifies everyone following this request.</sub>\n"
            f"<!-- state: {json.dumps(st)} -->")


def set_stage(issue, stage, details="", link="", model=None):
    if stage not in LABELS:
        raise SystemExit(f"unknown stage {stage}")
    found = find_comment(issue)
    st = state_of(found["body"]) if found else {}
    model = model or st.get("_model") or "model"
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M")
    order = [s for s, _ in STEPS]
    # Stages before this one are done; this one is done unless it is an in-progress stage.
    if stage in order:
        for s in order[:order.index(stage)]:
            st.setdefault(s, {"at": ""})["done"] = True
    entry = {"at": now, "details": details, "link": link, "done": stage not in ("evaluating",)}
    st["failed" if stage == "failed" else stage] = entry
    if stage in ("evaluating", "evidence", "validated"):
        st.pop("failed", None)   # a re-run after a failure
    st["_current"], st["_model"] = stage, model
    body = render(model, st)
    if found:
        gh("api", "-X", "PATCH", f"repos/{repo()}/issues/comments/{found['id']}", "-F", "body=@-", data=body)
        status_url = json.loads(gh("api", f"repos/{repo()}/issues/comments/{found['id']}", "--jq", "{u: .html_url}"))["u"]
    else:
        status_url = json.loads(gh("api", f"repos/{repo()}/issues/{issue}/comments", "-F", "body=@-", "--jq", "{u: .html_url}", data=body))["u"]
    # An edited comment notifies nobody: a short new comment per stage does.
    title = dict(STEPS).get(stage, "Platform evaluation failed")
    icon = {"failed": "❌", "evaluating": "⏳", "evidence": "👀"}.get(stage, "✅")
    note = (f"{icon} **{title}**" + (f": {details}" if details else "") + (f" ([link]({link}))" if link else "")
            + f"\n\n**Next:** {NEXT[stage]} · [Full status]({status_url})")
    if stage != "approved":   # the approval already has its own comment (model-intake-decision)
        gh("api", f"repos/{repo()}/issues/{issue}/comments", "-F", "body=@-", data=note)
    label, colour, desc = LABELS[stage]
    # REST only (labels and state), so it works wherever the GitHub API is reachable.
    r = subprocess.run(["gh", "api", f"repos/{repo()}/labels", "-f", f"name={label}", "-f", f"color={colour}",
                        "-f", f"description={desc}"], capture_output=True, text=True)
    if r.returncode and "already_exists" not in r.stdout + r.stderr:
        raise SystemExit(f"label {label}: {(r.stdout + r.stderr).strip()[:200]}")
    current = json.loads(gh("api", f"repos/{repo()}/issues/{issue}", "--jq", "[.labels[].name]"))
    for l in [l for l, _, _ in LABELS.values() if l != label and l in current]:
        gh("api", "-X", "DELETE", f"repos/{repo()}/issues/{issue}/labels/{l}")
    gh("api", f"repos/{repo()}/issues/{issue}/labels", "-f", f"labels[]={label}")
    if stage == "validated":
        gh("api", "-X", "PATCH", f"repos/{repo()}/issues/{issue}", "-f", "state=closed", "-f", "state_reason=completed")
    print(f"#{issue}: {stage}")


def issue_of(model):
    import yaml
    found = glob.glob(os.path.join(ROOT, "gateway", "foundry-accounts", "*", "models", model, "governance.yaml"))
    if not found:
        return None
    with open(found[0], encoding="utf-8") as fh:
        return (yaml.safe_load(fh) or {}).get("intake_issue")


def from_records(records_dir, environment, run_url):
    """After a deployment: onboarded models are deployed for evaluation; models moved to validated are complete."""
    for f in sorted(glob.glob(os.path.join(records_dir, "*.json"))):
        with open(f, encoding="utf-8") as fh:
            rec = json.load(fh)
        issue = (rec.get("governance") or {}).get("intake_issue")
        if not issue:
            continue
        event, model = rec.get("event", ""), rec["model"]
        if event == "onboarded":
            set_stage(issue, "deployed", f"in {environment}: model deployment and gateway registry ({rec.get('lifecycle')})", run_url, model)
        elif event.endswith("-> validated"):
            set_stage(issue, "validated", f"gateway registry updated in {environment}", run_url, model)


if __name__ == "__main__":
    a = sys.argv[1:]
    if not a or a[0] not in ("set", "model", "from-records"):
        sys.exit(__doc__)
    if a[0] == "set":
        set_stage(int(a[1]), a[2], *(a[3:5]))
    elif a[0] == "model":
        issue = issue_of(a[1])
        if not issue:
            print(f"{a[1]}: no intake issue in its governance.yaml; no status to update")
        else:
            set_stage(int(issue), a[2], *(a[3:5]), model=a[1])
    else:
        from_records(a[1], a[2], a[3])
