"""Model lifecycle settings (gateway/lifecycle.yaml) and what follows from them, shared by the intake, the provider
lifecycle check, the evaluation and the re-baseline.

  judge_for(profile)        the judge model of a model type (None for embedding models)
  judge_pin(profile)        (judge model, its deployed version)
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
