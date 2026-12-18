"""Dedicated capacity request: the model onboarding request form with "What do you need?" = dedicated capacity of a
model already on the platform -> a deployment file and its pull request.

  deployment_request.py check              reads the request (ISSUE_BODY); prints JSON: complete, errors, model, name,
                                           project, folder, file
  deployment_request.py render <out.yaml>  writes the deployment file (models/<model>/deployments/<name>.yaml)
  deployment_request.py summary            prints the pull request description for the AI platform

A dedicated deployment is the same model and version as the model's shared deployment, so it inherits the model's
validation: the request is refused unless the model is validated. The AI platform approves the capacity in the pull
request; Terraform repeats every check (gateway/terraform/platform-deployment).
"""
import glob
import json
import os
import re
import sys

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ACCOUNTS = os.path.join(ROOT, "gateway", "foundry-accounts")
# The onboarding form's fields that a dedicated capacity request uses (the "new model only" fields stay empty).
LABELS = {
    "What do you need?": "request_type", "Model name": "model", "Requesting project(s)": "project",
    "Dedicated deployment name (dedicated capacity only)": "name", "Deployment type (dedicated capacity only)": "sku",
    "Capacity requested (thousand tokens per minute)": "capacity", "Business use case": "reason",
}
DEDICATED = "Dedicated capacity of a model already on the platform"
REQUIRED = [k for k in LABELS.values() if k != "request_type"]
PLACEHOLDERS = {"_No response_", "None"}
SKUS = ["GlobalStandard", "DataZoneStandard", "Standard"]
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{0,62}$")
PROJECT_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


def parse(body):
    fields, current = {}, None
    for line in (body or "").splitlines():
        m = re.match(r"^###\s+(.*?)\s*$", line)
        if m:
            current = LABELS.get(m.group(1))
            if current:
                fields[current] = ""
            continue
        if current:
            fields[current] += line + "\n"
    return {k: "\n".join(l for l in v.splitlines() if l.strip() not in PLACEHOLDERS).strip() for k, v in fields.items()}


def model_folder(model):
    found = glob.glob(os.path.join(ACCOUNTS, "*", "models", model))
    return found[0] if len(found) == 1 else None


def load(path):
    with open(path, encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def taken_names(account):
    """Deployment names in use in a hosting account, and every model and dedicated deployment name on the gateway."""
    names = set()
    for f in glob.glob(os.path.join(ACCOUNTS, "*", "models", "*", "model.yaml")):
        names.add(os.path.basename(os.path.dirname(f)))
        if f.split(os.sep)[-4] == account:
            names.add(str((load(f).get("deployment") or {}).get("name", "")))
    for f in glob.glob(os.path.join(ACCOUNTS, "*", "models", "*", "deployments", "*.yaml")):
        names.add(os.path.basename(f)[:-5])
    return names


def check(fields):
    errors = []
    label = {v: k for k, v in LABELS.items()}
    for k in REQUIRED:
        if not fields.get(k):
            errors.append(f"**{label[k]}** is empty.")
    if fields.get("request_type") != DEDICATED:
        errors.append("**What do you need?** isn't \"Dedicated capacity of a model already on the platform\".")
    model = fields.get("model", "").lower()
    name = fields.get("name", "").lower()
    project = fields.get("project", "").lower()
    if "," in project or " " in project.strip():
        errors.append("**Requesting project(s)**: dedicated capacity belongs to one project; name only that one.")
    folder = model_folder(model) if model else None
    if model and not folder:
        errors.append(f"**Model name** `{model}` isn't on the platform. Ask for it first as a new model (same form, \"New model on the platform\").")
    elif folder:
        m = load(os.path.join(folder, "model.yaml"))
        state = ((load(os.path.join(folder, "governance.yaml")).get("lifecycle") or {}).get("state")
                 if os.path.exists(os.path.join(folder, "governance.yaml")) else None)
        if m.get("connected"):
            errors.append(f"`{model}` is a connected model (its endpoint belongs to the provider or the team): it has no "
                          "deployment on the platform to dedicate.")
        if state != "validated":
            errors.append(f"`{model}` is {state or 'not onboarded'}, not validated: a project gets its own capacity of a "
                          "model only once the model is validated.")
        if name and NAME_RE.match(name) and name in taken_names(folder.split(os.sep)[-3]):
            errors.append(f"**Dedicated deployment name** `{name}` is already used by a model or deployment: choose another.")
    if name and not NAME_RE.match(name):
        errors.append(f"**Dedicated deployment name** `{name}`: lowercase letters, digits, dots and hyphens, at most 63 characters.")
    if project and not PROJECT_RE.match(project):
        errors.append(f"**Requesting project(s)** `{project}`: lowercase letters, digits and hyphens.")
    if fields.get("sku") and fields["sku"] not in SKUS:
        errors.append(f"**Deployment type** `{fields['sku']}` isn't one of {', '.join(SKUS)}.")
    cap = fields.get("capacity", "")
    if cap and not (cap.isdigit() and int(cap) > 0):
        errors.append(f"**Capacity requested** `{cap}`: a whole number of thousand tokens per minute, above 0 (100 = 100,000 TPM).")
    rel = os.path.relpath(folder, ROOT) if folder else ""
    return {"complete": not errors, "errors": errors, "model": model, "name": name, "project": project,
            "folder": rel, "file": f"{rel}/deployments/{name}.yaml" if rel and name else ""}


def render(fields, out):
    r = check(fields)
    if not r["complete"]:
        sys.exit("The request isn't complete.")
    issue = os.environ.get("ISSUE_NUMBER", "")
    body = {"name": r["name"], "project": r["project"], "sku": fields["sku"], "capacity": int(fields["capacity"])}
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(f"# Dedicated deployment of {r['model']} for project {r['project']} (request #{issue}). The AI platform "
                 "approves the capacity in the pull request.\n")
        fh.write(yaml.safe_dump(body, sort_keys=False))


def summary(fields):
    r = check(fields)
    issue = os.environ.get("ISSUE_NUMBER", "")
    requester = os.environ.get("REQUESTER", "")
    return f"""## What you are approving: a dedicated deployment

| | |
|---|---|
| Model | `{r['model']}` (validated: this deployment is the same model and version, so it needs no evaluation of its own) |
| Project | `{r['project']}`: only this project can use it |
| Deployment | `{r['name']}`, {fields.get('sku')} |
| Capacity | {int(fields.get('capacity') or 0) * 1000:,} tokens per minute, from the subscription's quota for this model |
| Requested by | @{requester} in #{issue} |

**Why:** {" ".join((fields.get('reason') or '').split())}

**Check before approving:** the subscription has this much quota left for `{r['model']}` and this deployment type in the
hosting account's region (if not, the deployment fails at the merge). The plan on this pull request shows the
deployment to be created.

**What merging does:** the deployment, its gateway backend, its registry entry and its kill switch are created. The
project's calls are routed to it once its project configuration names it.

Closes #{issue}
"""


if __name__ == "__main__":
    f = parse(os.environ.get("ISSUE_BODY", ""))
    if len(sys.argv) == 2 and sys.argv[1] == "check":
        print(json.dumps(check(f)))
    elif len(sys.argv) == 3 and sys.argv[1] == "render":
        render(f, sys.argv[2])
    elif len(sys.argv) == 2 and sys.argv[1] == "summary":
        print(summary(f))
    else:
        sys.exit(__doc__)
