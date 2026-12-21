"""The model pipeline's rules: gateway/pipeline.yaml (pipeline, apply_mode, deployment_team).

  pipeline_config.py get <key>     prints the value (a list: comma-separated); a missing file or key: the default
  pipeline_config.py check         exits non-zero with what's wrong (ci)
"""
import os
import re
import sys

try:
    import yaml
except ImportError:   # a job without the repo's Python setup: the file is simple enough to read by hand
    yaml = None

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
PATH = os.path.join(ROOT, "gateway", "pipeline.yaml")
DEFAULTS = {"pipeline": "classic", "apply_mode": "AUTO", "deployment_team": []}
ALLOWED = {"pipeline": ("staged", "classic"), "apply_mode": ("AUTO", "MANUAL")}


def load():
    cfg = dict(DEFAULTS)
    if os.path.exists(PATH):
        with open(PATH, encoding="utf-8") as fh:
            text = fh.read()
        cfg.update((yaml.safe_load(text) if yaml else simple(text)) or {})
    cfg["apply_mode"] = str(cfg.get("apply_mode", "AUTO")).upper()
    cfg["pipeline"] = str(cfg.get("pipeline", "classic")).lower()
    cfg["deployment_team"] = [str(x).lstrip("@").strip() for x in (cfg.get("deployment_team") or [])]
    return cfg


def simple(text):
    """'key: value' and '  - item' lines; comments and blank lines ignored."""
    out, key = {}, None
    for line in text.splitlines():
        line = line.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        m = re.match(r"^([a-z_]+):\s*(.*)$", line)
        if m:
            key, val = m.group(1), m.group(2).strip()
            out[key] = [] if val in ("", "[]") else val.strip("'\"")
        elif key and re.match(r"^\s+-\s+", line):
            out.setdefault(key, [])
            if not isinstance(out[key], list):
                out[key] = []
            out[key].append(re.sub(r"^\s+-\s+", "", line).strip("'\""))
    return out


def errors(cfg):
    out = [f"{k}: '{cfg[k]}' isn't one of {', '.join(v)}" for k, v in ALLOWED.items() if cfg[k] not in v]
    unknown = sorted(set(cfg) - set(DEFAULTS))
    if unknown:
        out.append(f"unknown keys: {', '.join(unknown)}")
    if cfg["apply_mode"] == "MANUAL" and not cfg["deployment_team"]:
        out.append("apply_mode MANUAL needs deployment_team: the GitHub logins that confirm a manual apply")
    return out


if __name__ == "__main__":
    cfg = load()
    if sys.argv[1:2] == ["get"] and len(sys.argv) == 3 and sys.argv[2] in DEFAULTS:
        v = cfg[sys.argv[2]]
        print(",".join(v) if isinstance(v, list) else v)
    elif sys.argv[1:] == ["check"]:
        errs = errors(cfg)
        for e in errs:
            print(f"gateway/pipeline.yaml: {e}", file=sys.stderr)
        sys.exit(1 if errs else 0)
    else:
        sys.exit(__doc__)
