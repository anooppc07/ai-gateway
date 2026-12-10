"""Provider lifecycle check: when does each onboarded model version stop being served by its provider?

  lifecycle_check.py check <out.json>     every onboarded model that isn't retired: the provider's retirement date and
                                          lifecycle status; writes findings and prints a summary table
  lifecycle_check.py available <account>  models the hosting account can deploy, generally available and not
                                          deprecated, with their retirement dates (for choosing what to onboard)

Sources: for Foundry models, the Models API of the hosting account (az cognitiveservices account list-models):
lifecycleStatus, deprecation.inference and each SKU's deprecationDate; the earliest date that applies to the model's
deployment type is its retirement. For connected models, governance.yaml connected.provider_retirement (recorded at
intake). Fine-tuned models: the base model's dates (governance.yaml training.base_model), when the API lists it.

Findings, per model:
  ok              more than NOTICE_DAYS before retirement
  notice-window   NOTICE_DAYS or fewer before retirement and no retirement notice yet: start the retirement process
  notice-given    a retirement notice exists; its date must be before the provider's
  deprecated      the provider has deprecated it (lifecycleStatus Deprecating or Deprecated)
  unknown         no date found (not listed by the API, or no date recorded)
Settings (notice window, migration buffer) are in gateway/lifecycle.yaml. The judge model (evaluation.judge there) is marked: it needs a replacement before it enters retiring.

Nothing is changed here: the workflow opens or updates one issue per model that needs action.
"""
import datetime
import glob
import json
import os
import subprocess
import sys

import yaml

import lifecycle_config

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ACCOUNTS = os.path.join(ROOT, "gateway", "foundry-accounts")
NOTICE_DAYS = lifecycle_config.retirement("notice_days")              # gateway/lifecycle.yaml
BUFFER_DAYS = lifecycle_config.retirement("migration_buffer_days")
DEPRECATED = {"deprecating", "deprecated", "retired"}


def load(path):
    with open(path, encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def judge_models():
    j = (lifecycle_config.settings().get("evaluation") or {}).get("judge") or {}
    return {j.get("default"), *(j.get("profiles") or {}).values()} - {None}


def az_models(account, cfg):
    out = subprocess.run(["az", "cognitiveservices", "account", "list-models", "--name", account,
                          "--resource-group", cfg["resource_group"], "--subscription", str(cfg["subscription_id"]),
                          "-o", "json"], capture_output=True, text=True)
    if out.returncode:
        sys.exit(f"Models API for {account}: {out.stderr.strip()[:400]}")
    return json.loads(out.stdout or "[]")


def as_date(value):
    if not value:
        return None
    try:
        return datetime.date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def provider_dates(entry, sku):
    """The retirement date that applies to a deployment of this SKU, and the lifecycle status."""
    dates = [as_date((entry.get("deprecation") or {}).get("inference"))]
    for s in entry.get("skus") or []:
        if s.get("name") == sku:
            dates.append(as_date(s.get("deprecationDate")))
    dates = [d for d in dates if d]
    return (min(dates) if dates else None), (entry.get("lifecycleStatus") or "")


def find(models, name, version):
    for e in models:
        m = e.get("model") or e   # the CLI returns the model fields at the top level; older versions nest them
        if m.get("name") == name and str(m.get("version")) == str(version):
            return m
    return None


def check(out_file):
    today = datetime.date.today()
    judges = judge_models()
    listings, findings = {}, []
    for acc_file in sorted(glob.glob(os.path.join(ACCOUNTS, "*", "account.yaml"))):
        account = os.path.basename(os.path.dirname(acc_file))
        cfg = load(acc_file)
        for mfile in sorted(glob.glob(os.path.join(os.path.dirname(acc_file), "models", "*", "model.yaml"))):
            folder = os.path.dirname(mfile)
            name = os.path.basename(folder)
            model, gov = load(mfile), load(os.path.join(folder, "governance.yaml"))
            life = gov.get("lifecycle") or {}
            state = life.get("state")
            if state == "retired":
                continue
            f = {"model": name, "account": account, "version": str(model["model"]["version"]), "state": state,
                 "judge": name in judges, "source": "", "status": "", "date": None}
            if model.get("connected") and model.get("api") == "score":
                # A team's own classic ML model: no provider retires it; its retirement is the team's notice.
                f["source"] = "team-owned (no provider date)"
                date, status = None, "team-owned"
            elif model.get("connected"):
                f["source"] = "connected: governance.yaml connected.provider_retirement"
                date, status = as_date((gov.get("connected") or {}).get("provider_retirement")), ""
            else:
                if account not in listings:
                    listings[account] = az_models(account, cfg)
                lookup_name, lookup_version = model["model"]["name"], model["model"]["version"]
                base = (gov.get("training") or {}).get("base_model")
                if base and (model.get("deployment") or {}).get("existing"):
                    parts = str(base).split()   # "gpt-4.1-mini 2025-04-14"
                    if len(parts) == 2:
                        lookup_name, lookup_version = parts
                    f["source"] = f"Models API, base model {base}"
                else:
                    f["source"] = "Models API"
                entry = find(listings[account], lookup_name, lookup_version)
                if entry is None:
                    date, status = None, "not listed"
                else:
                    date, status = provider_dates(entry, (model.get("deployment") or {}).get("sku", "GlobalStandard"))
            f["status"] = status
            f["date"] = date.isoformat() if date else None
            f["days_left"] = (date - today).days if date else None
            notice = life.get("retirement") or {}
            if status.lower() in DEPRECATED:
                f["finding"] = "deprecated"
            elif status == "team-owned":
                f["finding"] = "ok"
            elif date is None:
                f["finding"] = "unknown"
            elif state == "retiring":
                f["finding"] = "notice-given"
                nd = as_date(notice.get("date"))
                f["notice_date"] = notice.get("date")
                # The platform date must leave the migration buffer before the provider's date.
                f["notice_after_provider"] = bool(nd and nd > date - datetime.timedelta(days=BUFFER_DAYS))
            elif f["days_left"] <= NOTICE_DAYS:
                f["finding"] = "notice-window"
            else:
                f["finding"] = "ok"
            f["action"] = (f["finding"] in ("notice-window", "deprecated")
                           or bool(f.get("notice_after_provider")))
            findings.append(f)
    with open(out_file, "w", encoding="utf-8") as fh:
        json.dump({"checked": today.isoformat(), "notice_days": NOTICE_DAYS, "findings": findings}, fh, indent=2)
    rows = [f"| {f['model']}{' (judge)' if f['judge'] else ''} | {f['version']} | {f['state']} | {f['date'] or '—'} | "
            f"{f['days_left'] if f['days_left'] is not None else '—'} | {f['status'] or '—'} | {f['finding']} | {f['source']} |"
            for f in findings]
    print(f"### Provider lifecycle check ({today.isoformat()}, notice window {NOTICE_DAYS} days)\n\n"
          "| Model | Version | State | Provider retirement | Days left | Provider status | Finding | Source |\n"
          "|---|---|---|---|---|---|---|---|\n" + "\n".join(rows))


def issue_body(f):
    """The issue for a model that needs action."""
    judge = ("\n\n**This is the judge model.** Approve a new judge in `gateway/lifecycle.yaml` before it "
             "enters retiring; packs then pin the new judge version and baselines are re-evaluated." if f["judge"] else "")
    if f["finding"] == "deprecated":
        what = f"The provider reports **{f['model']}** {f['version']} as **{f['status']}**."
    elif f.get("notice_after_provider"):
        what = (f"The retirement notice of **{f['model']}** sets {f['notice_date']}, less than {BUFFER_DAYS} days before "
                f"the provider's retirement on **{f['date']}** (gateway/lifecycle.yaml migration_buffer_days): calls fail "
                "from the provider's date. Bring the platform date forward.")
    else:
        what = (f"The provider retires **{f['model']}** {f['version']} on **{f['date']}** ({f['days_left']} days). Provider "
                "retirement dates can't be extended.")
    return f"""<!-- lifecycle-check:{f['model']} -->
{what}{judge}

| | |
|---|---|
| Model | `{f['model']}` version {f['version']}, lifecycle **{f['state']}** |
| Provider retirement | {f['date'] or 'unknown'} ({f['source']}) |
| Provider status | {f['status'] or '—'} |

**Next steps**

1. Choose the replacement (the provider names one 90–120 days before retirement) and onboard it with **Replaces
   model** `{f['model']}`, so it is evaluated against this model.
2. Once the replacement is validated, give **{f['model']}** a retirement notice (workflow *model-retirement*, action
   *notice*) with a date at least {BUFFER_DAYS} days before {f['date'] or 'the provider date'}, leaving projects time to move.

Raised by the scheduled *model-lifecycle-check*; it updates this issue while the finding stands.
"""


def available(account):
    cfg = load(os.path.join(ACCOUNTS, account, "account.yaml"))
    today = datetime.date.today()
    rows = []
    for e in az_models(account, cfg):
        m = e.get("model") or e
        status = (m.get("lifecycleStatus") or "")
        if status.lower() in DEPRECATED or "preview" in status.lower():
            continue
        date, _ = provider_dates(m, "GlobalStandard")
        skus = sorted({s.get("name") for s in m.get("skus") or []})
        if "GlobalStandard" not in skus:
            continue
        caps = m.get("capabilities") or {}
        kind = "embedding" if caps.get("embeddings") == "true" else ("chat" if caps.get("chatCompletion") == "true" else "")
        if not kind:
            continue
        rows.append((m.get("name"), str(m.get("version")), kind, status or "—", date.isoformat() if date else "—",
                     (date - today).days if date else ""))
    print(f"### Deployable in {account} (Global Standard, generally available)\n\n"
          "| Model | Version | Kind | Status | Retirement | Days left |\n|---|---|---|---|---|---|")
    for r in sorted(rows):
        print("| " + " | ".join(str(x) for x in r) + " |")


if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] not in ("check", "available", "issue"):
        sys.exit(__doc__)
    if sys.argv[1] == "check":
        check(sys.argv[2])
    elif sys.argv[1] == "available":
        available(sys.argv[2])
    else:   # issue <findings.json> <model>: the issue body for that model
        with open(sys.argv[2], encoding="utf-8") as fh:
            print(issue_body(next(f for f in json.load(fh)["findings"] if f["model"] == sys.argv[3])))
