"""A repeat request for a model already on the platform: the requesting project gets its own deployment of it.

  deployment_request.py kind               prints "deployment" when the request (ISSUE_BODY) names a model already on
                                           the platform, else "model" (a new model: the model intake)
  deployment_request.py check              prints JSON: complete, errors, model, name, project, folder, file
  deployment_request.py render <out.yaml>  writes models/<model>/deployments/<name>.yaml
  deployment_request.py summary            prints the pull request description for the AI platform

The request is the ordinary model onboarding request. When its model is already on the platform, the requesting
project gets a deployment of the same model and version with its own capacity (a dedicated deployment): it inherits
the model's validation, so there's no evaluation of its own; the AI platform approves the capacity in the pull
request. Name: <model>-<project>; deployment type: the model's own. Terraform repeats every check.
"""
import glob
import json
import os
import re
import sys

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ACCOUNTS = os.path.join(ROOT, "gateway", "foundry-accounts")
# The onboarding form's fields this path uses.
LABELS = {
    "Model name": "model", "Model version": "version", "Requesting project(s)": "project",
    "Capacity requested (thousand tokens per minute)": "capacity", "Business use case": "reason",
}
PLACEHOLDERS = {"_No response_", "None"}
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
    found = glob.glob(os.path.join(ACCOUNTS, "*", "models", model)) if model else []
    return found[0] if len(found) == 1 else None


def load(path):
    with open(path, encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def kind(fields):
    return "deployment" if model_folder(fields.get("model", "").lower()) else "model"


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
    model = fields.get("model", "").lower()
    project = fields.get("project", "").lower().strip()
    folder = model_folder(model)
    name = f"{model}-{project}" if model and PROJECT_RE.match(project) else ""
    sku = ""
    if not folder:
        errors.append(f"`{model}` isn't on the platform: this is a new model request (model intake).")
    else:
        m = load(os.path.join(folder, "model.yaml"))
        sku = str((m.get("deployment") or {}).get("sku", ""))
        gov = os.path.join(folder, "governance.yaml")
        state = ((load(gov).get("lifecycle") or {}).get("state")) if os.path.exists(gov) else None
        live = str((m.get("model") or {}).get("version", ""))
        asked = fields.get("version", "")
        if asked and asked != live:
            errors.append(f"`{model}` is on the platform at version {live}, not {asked}. A different version is a change to "
                          "the model itself (evaluated and approved again), not a project's own deployment; ask the AI "
                          "platform.")
        if m.get("connected"):
            errors.append(f"`{model}` is a connected model: it runs on its provider's or team's endpoint, so the platform "
                          "can't deploy it again for a project. Ask the endpoint's owner for capacity.")
        if state != "validated":
            errors.append(f"`{model}` is {state or 'not onboarded'}, not validated: a project gets its own deployment of a "
                          "model once the model is validated. Ask again then.")
    if not project:
        errors.append("**Requesting project(s)** is empty: name the project that will own the deployment.")
    elif "," in project or " " in project:
        errors.append("**Requesting project(s)**: a model that's already on the platform is deployed again for one "
                      "project; name only that one.")
    elif not PROJECT_RE.match(project):
        errors.append(f"**Requesting project(s)** `{project}`: lowercase letters, digits and hyphens.")
    elif folder and name in taken_names(folder.split(os.sep)[-3]):
        errors.append(f"`{project}` already has its own deployment of `{model}` (`{name}`). To change its capacity, edit "
                      "its file in a pull request.")
    if name and not NAME_RE.match(name):
        errors.append(f"The deployment name `{name}` is too long (at most 63 characters).")
    cap = fields.get("capacity", "")
    if not (cap.isdigit() and int(cap) > 0):
        errors.append(f"**Capacity requested** `{cap}`: a whole number of thousand tokens per minute, above 0 "
                      "(100 = 100,000 TPM).")
    if not fields.get("reason"):
        errors.append("**Business use case** is empty: why does the project need its own capacity?")
    rel = os.path.relpath(folder, ROOT) if folder else ""
    return {"complete": not errors, "errors": errors, "model": model, "name": name, "project": project,
            "sku": sku, "folder": rel, "file": f"{rel}/deployments/{name}.yaml" if rel and name else ""}


def render(fields, out):
    r = check(fields)
    if not r["complete"]:
        sys.exit("The request isn't complete.")
    issue = os.environ.get("ISSUE_NUMBER", "")
    body = {"name": r["name"], "project": r["project"], "sku": r["sku"], "capacity": int(fields["capacity"])}
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(f"# {r['project']}'s own deployment of {r['model']} (request #{issue}). The AI platform approves the "
                 "capacity in the pull request.\n")
        fh.write(yaml.safe_dump(body, sort_keys=False))


def summary(fields):
    r = check(fields)
    issue = os.environ.get("ISSUE_NUMBER", "")
    requester = os.environ.get("REQUESTER", "")
    return f"""## What you are approving: {r['project']}'s own deployment of {r['model']}

`{r['model']}` is already on the platform and validated, so this request gives the requesting project **its own
deployment** of it: the same model and version, with its own capacity. No new evaluation: it inherits the model's.

| | |
|---|---|
| Model | `{r['model']}` |
| Project | `{r['project']}`: only this project can use this deployment |
| Deployment | `{r['name']}`, {r['sku']} (the model's deployment type) |
| Capacity | {int(fields.get('capacity') or 0) * 1000:,} tokens per minute, from the subscription's quota for this model |
| Requested by | @{requester} in #{issue} |

**Why:** {" ".join((fields.get('reason') or '').split())}

**Check before approving:** the subscription has this much quota left for `{r['model']}` in this deployment type and
the hosting account's region (if not, the deployment fails at the merge). The plan on this pull request shows the
deployment to be created.

**What merging does:** the deployment, its gateway backend, its registry entry and its kill switch are created.

Closes #{issue}
"""


if __name__ == "__main__":
    f = parse(os.environ.get("ISSUE_BODY", ""))
    if len(sys.argv) == 2 and sys.argv[1] == "kind":
        print(kind(f))
    elif len(sys.argv) == 2 and sys.argv[1] == "check":
        print(json.dumps(check(f)))
    elif len(sys.argv) == 3 and sys.argv[1] == "render":
        render(f, sys.argv[2])
    elif len(sys.argv) == 2 and sys.argv[1] == "summary":
        print(summary(f))
    else:
        sys.exit(__doc__)
