"""Model lifecycle settings (gateway/lifecycle.yaml) and what follows from them, shared by the intake, the provider
lifecycle check, the evaluation and the re-baseline.

  judge_for(profile)        the judge model of a model type (None for embedding models)
  judge_pin(profile)        (judge model, its deployed version)
  stale_baselines()         validated chat models whose approved baseline wasn't scored by the current judge version:
                            new evaluations wait until they are re-baselined
"""
import glob
import os

import yaml

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ACCOUNTS = os.path.join(ROOT, "gateway", "foundry-accounts")
SETTINGS = os.path.join(ROOT, "gateway", "lifecycle.yaml")
DEFAULTS = {"notice_days": 120, "intake_min_days": 120, "migration_buffer_days": 30}
IN_USE = ("validated", "retiring")


def _load(path):
    with open(path, encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def settings():
    return _load(SETTINGS) if os.path.exists(SETTINGS) else {}


def retirement(key):
    return int((settings().get("retirement") or {}).get(key, DEFAULTS[key]))


def model_folder(name):
    found = glob.glob(os.path.join(ACCOUNTS, "*", "models", name))
    return found[0] if len(found) == 1 else None


def model_yaml(name):
    f = model_folder(name)
    return _load(os.path.join(f, "model.yaml")) if f else {}


def governance(name):
    f = model_folder(name)
    return _load(os.path.join(f, "governance.yaml")) if f else {}


def judge_for(profile):
    if profile == "embedding":
        return None
    j = (settings().get("evaluation") or {}).get("judge") or {}
    return (j.get("profiles") or {}).get(profile) or j.get("default")


def judge_pin(profile):
    judge = judge_for(profile)
    if not judge:
        return None, None
    m = model_yaml(judge)
    if not m:
        raise SystemExit(f"The judge {judge} (gateway/lifecycle.yaml) isn't a model on the platform.")
    return judge, str(m["model"]["version"])


def stale_baselines():
    """[(model, why)] for every validated or retiring chat model (not a judge itself) whose approved evaluation wasn't
    scored by its type's current judge at its deployed version."""
    out = []
    judges = set()
    for mfile in sorted(glob.glob(os.path.join(ACCOUNTS, "*", "models", "*", "model.yaml"))):
        name = os.path.basename(os.path.dirname(mfile))
        m = _load(mfile)
        if m.get("profile") == "embedding":
            continue
        judges.add(judge_for(m.get("profile")))
    for mfile in sorted(glob.glob(os.path.join(ACCOUNTS, "*", "models", "*", "model.yaml"))):
        name = os.path.basename(os.path.dirname(mfile))
        m = _load(mfile)
        if m.get("profile") == "embedding" or name in judges:
            continue
        life = governance(name).get("lifecycle") or {}
        if life.get("state") not in IN_USE:
            continue
        judge, version = judge_pin(m.get("profile"))
        ev = life.get("evaluation") or {}
        if ev.get("judge") != judge or str(ev.get("judge_version") or "") != version:
            had = f"{ev.get('judge') or 'no judge recorded'} {ev.get('judge_version') or '(version not recorded)'}"
            out.append((name, f"baseline scored by {had}; current judge {judge} {version}"))
    return out
