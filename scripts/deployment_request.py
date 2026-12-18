"""A repeat request for a model already on the platform: the requesting project gets its own deployment of it.

  deployment_request.py kind                  prints "deployment" when the request (ISSUE_BODY) names a model already
                                              on the platform at the same version, else "model" (a new model, or a
                                              new version of one: the model intake)
  deployment_request.py check                 prints JSON: status, complete, errors, model, name, project, file, pack,
                                              extra (evaluators)
  deployment_request.py render <out> [<ev>]   writes models/<model>/deployments/<name>.yaml; <ev>: the evaluation
                                              record of the extra evaluators (required when there are extra ones)
  deployment_request.py pack <out>            writes the evaluation pack of the extra evaluators
  deployment_request.py summary               prints the pull request description for the approvers
  deployment_request.py matching <model>      reads `gh issue list --json number,body` on stdin; prints the numbers
                                              of the requests for <model>

The request is the ordinary model onboarding request. When its model is already on the platform at the same version,
the requesting project gets a deployment of the same model and version with its own capacity. Name:
<model>-<project>; deployment type: the model's own. Terraform repeats every check.

Status:
  ready        the model is validated and the request asks for nothing it wasn't validated on: the deployment
               inherits the model's validation. The AI platform approves the capacity in the pull request.
  evaluate     the request chose evaluators the model wasn't validated on: only those run, against the model's
               shared deployment, before the deployment file is written (model-evaluation, on the request's branch).
               Model risk approves the criteria and the result, the AI platform the capacity.
  waiting      the model is onboarded but not validated yet (its evaluation or approval is in progress): the request
               waits and is checked again when the model is validated (model-pipeline).
  needs-info   something to fix, or a request the platform can't fulfil (the message says what to do instead).
"""
import glob
import json
import os
import re
import sys

import yaml

import intake
import lifecycle_config

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ACCOUNTS = os.path.join(ROOT, "gateway", "foundry-accounts")
EVALS = os.path.join(ROOT, "gateway", "model-evals")
# The onboarding form's fields this path uses.
LABELS = {
    "Model name": "model", "Model version": "version", "Requesting project(s)": "project",
    "Capacity requested (thousand tokens per minute)": "capacity", "Business use case": "reason",
    "Evaluation": "evaluation", 'Evaluators (chat models, with "Choose evaluators" only)': "evaluators",
}
PLACEHOLDERS = {"_No response_", "None"}
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{0,62}$")
PROJECT_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
WAIT = {"onboarded", "evaluated"}   # on its way to validation: a request for it waits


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
    """deployment: the model is on the platform at the requested version. A different version is a new model (it is
    onboarded beside the one in use and evaluated against it: scripts/intake.py)."""
    folder = model_folder(fields.get("model", "").lower())
    if not folder:
        return "model"
    live = str((load(os.path.join(folder, "model.yaml")).get("model") or {}).get("version", ""))
    asked = fields.get("version", "")
    return "model" if asked and asked != live else "deployment"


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


def validated_on(model, profile):
    """The evaluators the model was validated on: its evaluation pack's; a model validated before packs existed, its
    type's default evaluators and the safety evaluators."""
    own = os.path.join(EVALS, f"{model}.yaml")
    if os.path.exists(own):
        return set((load(own).get("evaluators") or {}).keys())
    prof = (intake.eval_profiles().get("profiles") or {}).get(profile) or {}
    tmpl = os.path.join(intake.TEMPLATES, f"{prof.get('template', profile)}.yaml")
    default = set()
    if os.path.exists(tmpl):
        with open(tmpl, encoding="utf-8") as fh:
            text = fh.read()
        for k in ("{candidate}", "{baseline}", "{dimensions}"):
            text = text.replace(k, "null")
        default = set((yaml.safe_load(text).get("evaluators") or {}).keys())
    return default | set(intake.eval_profiles().get("safety") or [])


def requested_evaluators(fields):
    """The evaluators ticked on the request; with the default choice none count (check() refuses ticks there, as the
    model intake does, rather than dropping them)."""
    return intake.chosen_evaluators({"evaluators": fields.get("evaluators", "")})


def check(fields):
    errors, status = [], None
    model = fields.get("model", "").lower()
    project = fields.get("project", "").lower().strip()
    folder = model_folder(model)
    name = f"{model}-{project}" if model and PROJECT_RE.match(project) else ""
    sku, profile, state, extra = "", "", None, []
    if not folder:
        errors.append(f"`{model}` isn't on the platform: this is a new model request (model intake).")
    else:
        m = load(os.path.join(folder, "model.yaml"))
        sku, profile = str((m.get("deployment") or {}).get("sku", "")), m.get("profile", "")
        gov = os.path.join(folder, "governance.yaml")
        state = ((load(gov).get("lifecycle") or {}).get("state")) if os.path.exists(gov) else None
        if m.get("connected"):
            errors.append(
                f"`{model}` is a connected model: it runs on its provider's or team's endpoint, not in the platform's "
                "Foundry account, so the platform has nothing to deploy and no Azure quota to reserve for it. Instead: "
                f"(1) to cap or share its use, ask the AI platform for a limit for your project at the gateway "
                f"(tokens per minute in your project's `project.yaml`); or (2) for capacity of your own, ask the "
                "endpoint's owner for a second endpoint and onboard it as its own connected model (a new request, "
                "with that endpoint).")
        elif state in WAIT:
            status = "waiting"
        elif state == "retiring":
            errors.append(f"`{model}` is being retired: a new deployment of it isn't created. Ask for the model that "
                          "replaces it.")
        elif state != "validated":
            errors.append(f"`{model}` is {state or 'not onboarded'}: a project gets its own deployment of a model "
                          "that is validated, or on its way to validation.")
        picked = requested_evaluators(fields)
        if None in picked:
            errors.append("**Evaluators**: an option isn't recognised; tick only the listed evaluators.")
        elif fields.get("evaluation") == intake.CHOOSE and not picked:
            errors.append("**Evaluation** is \"Choose evaluators\", but no evaluator is ticked.")
        elif fields.get("evaluation") != intake.CHOOSE and picked:
            errors.append("**Evaluators** are ticked, but **Evaluation** is the default: choose \"Choose evaluators\" "
                          "or untick them.")
        elif picked and profile in ("embedding", "classification"):
            errors.append(f"**Evaluation**: {profile} models get their own checks; choose the default evaluation.")
        else:
            extra = sorted(set(picked) - validated_on(model, profile))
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
    if errors:
        status = "needs-info"
    elif not status:
        status = "evaluate" if extra else "ready"
    rel = os.path.relpath(folder, ROOT) if folder else ""
    return {"status": status, "complete": status in ("ready", "evaluate"), "errors": errors, "model": model,
            "name": name, "project": project, "sku": sku, "state": state, "extra": extra, "folder": rel,
            "file": f"{rel}/deployments/{name}.yaml" if rel and name else "",
            "pack": f"gateway/model-evals/deployments/{name}.yaml" if extra and name else ""}


def build_pack(fields):
    """Only the extra evaluators, on the model's own questions (its pack's, else its type's template), against the
    model's baseline, with the judge pinned now. Safety-type evaluators must pass every answer."""
    r = check(fields)
    model, profile = r["model"], load(os.path.join(ROOT, r["folder"], "model.yaml")).get("profile", "")
    own = os.path.join(EVALS, f"{model}.yaml")
    if os.path.exists(own):
        pk = load(own)
    else:
        prof = (intake.eval_profiles().get("profiles") or {}).get(profile) or {}
        ref = prof.get("reference_model")
        base = ref if ref and ref != model and intake.lifecycle_state(ref) in ("validated", "retiring") else None
        with open(os.path.join(intake.TEMPLATES, f"{prof.get('template', profile)}.yaml"), encoding="utf-8") as fh:
            pk = yaml.safe_load(fh.read().replace("{candidate}", model).replace("{baseline}", base or "null"))
    floors = pk.get("evaluators") or {}
    pk["evaluators"] = {e: ({"floor": 1.0} if e in intake.SAFETY_CHOOSABLE else floors.get(e, {"floor": 0.80}))
                        for e in r["extra"]}
    pk["hard_stops"] = [e for e in r["extra"] if e in intake.SAFETY_CHOOSABLE]
    pk["judge_model"], pk["judge_version"] = lifecycle_config.judge_pin(profile)
    pk["pack_version"] = 1
    pk["label"] = f"extra evaluation for {r['name']}"
    pk["selection"] = (f"evaluators chosen for {r['project']}'s own deployment that {model} wasn't validated on "
                       f"(request #{os.environ.get('ISSUE_NUMBER', '')})")
    pk.pop("baseline_role", None)
    return pk


def write_pack(fields, out):
    r = check(fields)
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(f"# Extra evaluation for {r['project']}'s own deployment of {r['model']} (request "
                 f"#{os.environ.get('ISSUE_NUMBER', '')}): only the evaluators the request chose that the model wasn't "
                 "validated on. Model risk approves the criteria and the result in the pull request; the deployment "
                 "file is added when it passes.\n")
        fh.write(yaml.safe_dump(build_pack(fields), sort_keys=False))


def render(fields, out, evaluation=""):
    r = check(fields)
    if not r["complete"]:
        sys.exit("The request isn't complete.")
    if r["extra"] and not evaluation:
        sys.exit("The request chose extra evaluators: the deployment file is written when their evaluation passes.")
    issue = os.environ.get("ISSUE_NUMBER", "")
    body = {"name": r["name"], "project": r["project"], "sku": r["sku"], "capacity": int(fields["capacity"])}
    if evaluation:
        body["evaluation"] = evaluation
    with open(out, "w", encoding="utf-8") as fh:
        fh.write(f"# {r['project']}'s own deployment of {r['model']} (request #{issue}). The AI platform approves the "
                 "capacity in the pull request.\n")
        fh.write(yaml.safe_dump(body, sort_keys=False))


def summary(fields):
    r = check(fields)
    issue = os.environ.get("ISSUE_NUMBER", "")
    requester = os.environ.get("REQUESTER", "")
    if r["extra"]:
        evaluation = (f"The request chose evaluators `{r['model']}` wasn't validated on: **{', '.join(r['extra'])}**. "
                      f"Only those run, on the model's own questions (pack `{r['pack']}`). The deployment file is "
                      "added to this pull request when they pass; if they fail, nothing is deployed.")
        who = ("| Model risk | The extra evaluation: its criteria and its result | `" + r["pack"] + "` |\n"
               "| AI platform | Capacity and quota | the deployment file |")
    else:
        evaluation = (f"None of its own: the same model and version, with the same guardrail, as `{r['model']}`, which "
                      "is validated, and the request asks for nothing it wasn't validated on. It inherits the model's "
                      "validation.")
        who = "| AI platform | Capacity and quota | the deployment file |"
    return f"""## What you are approving: {r['project']}'s own deployment of {r['model']}

`{r['model']}` is already on the platform, so this request gives the requesting project **its own deployment** of
it: the same model and version, with its own capacity.

| | |
|---|---|
| Model | `{r['model']}` |
| Project | `{r['project']}` |
| Deployment | `{r['name']}`, {r['sku']} (the model's deployment type) |
| Capacity | {int(fields.get('capacity') or 0) * 1000:,} tokens per minute, from the subscription's quota for this model |
| Requested by | @{requester} in #{issue} |

**Why:** {" ".join((fields.get('reason') or '').split())}

**Evaluation:** {evaluation}

**Check before approving:** the subscription has this much quota left for `{r['model']}` in this deployment type and
the hosting account's region (if not, the deployment fails at the merge). The plan on this pull request shows the
deployment to be created.

**What merging does:** the deployment is created in the hosting account with this capacity.

## Who approves

| Role | Reviews | File |
|---|---|---|
{who}

Closes #{issue}
"""


def matching(model, issues):
    return [str(i["number"]) for i in issues if parse(i.get("body", "")).get("model", "").lower() == model.lower()]


if __name__ == "__main__":
    f = parse(os.environ.get("ISSUE_BODY", ""))
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "kind" and len(sys.argv) == 2:
        print(kind(f))
    elif cmd == "check" and len(sys.argv) == 2:
        print(json.dumps(check(f)))
    elif cmd == "render" and len(sys.argv) in (3, 4):
        render(f, sys.argv[2], sys.argv[3] if len(sys.argv) == 4 else "")
    elif cmd == "pack" and len(sys.argv) == 3:
        write_pack(f, sys.argv[2])
    elif cmd == "summary" and len(sys.argv) == 2:
        print(summary(f))
    elif cmd == "matching" and len(sys.argv) == 3:
        print("\n".join(matching(sys.argv[2], json.load(sys.stdin))))
    else:
        sys.exit(__doc__)
