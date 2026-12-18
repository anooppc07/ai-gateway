"""Platform model evaluation (Phase 1 step 3, test bed G4): a candidate model against the model it would replace, and
the pull request that asks model risk to validate it.

  model_eval.py run <pack.yaml> <out.json>   evaluate; writes the evaluation record; exits 1 on a failed verdict
  model_eval.py calibrate <judge> <pack> <out.json> [<current judge>]
                                             judge calibration: agreement with human labels (and the current judge)
  model_eval.py propose <pack.yaml> <record.json> <blob>
                                             on a pass: sets the candidate's governance.yaml lifecycle to validated,
                                             with replaces: <baseline> and the evaluation evidence (record blob
                                             <blob> in the immutable store); prints the pull request description

run: in the platform evaluation Foundry project "platform-eval" of the hosting account (created by the platform
stack; independent of any use-case project). The target is each model's deployment itself (Foundry azure_ai_model
target), so the evaluation measures the model, not the gateway path: gateway limits and content safety are part of
each project's own agent evaluation. Candidate, baseline and judge must be in the same hosting account. Both models
answer the same queries; the same judge scores both. The verdict is a coverage check, then four checks, all required:
  floors         candidate pass rate per evaluator >= its floor
  hard stops     listed evaluators pass every item
  no regression  candidate pass rate >= baseline pass rate - margin (non-inferiority), per evaluator
  budget         p95 target latency, tokens per answer and cost per answer (as the Foundry report shows them), each
                 within the pack's ratio of the baseline's
Coverage: per evaluator and model, at least min_coverage of the queries scored (default 1.0).
The judge: the judge approved in gateway/lifecycle.yaml for the model's type (a change is approved on calibration
evidence, workflow model-judge-change). Candidate and baseline are scored by it in the same run; the record names its
version. Pass rates are shown with a 95%
Wilson confidence interval. The dataset is frozen in the pack; the record holds its SHA-256.

Embedding packs (kind: embedding) have no judge: the pipeline embeds the pack's corpus and queries with each model's
deployment, checks every vector's size, ranks the corpus by cosine similarity and computes recall@k, and measures
latency and tokens per call. Same verdict rules: floor, no regression against the baseline, budget.

The candidate must be onboarded (governance.yaml lifecycle.state onboarded or evaluated). The evaluation itself
decides nothing: a pass opens a pull request, and model risk's approval of it is the validation.
"""
import datetime
import glob
import hashlib
import json
import os
import re
import sys
import time
import warnings

import yaml

import lifecycle_config

# The openai SDK warns that OpenAI's own Evals API shuts down (Nov 30, 2026). The pipeline calls Foundry's evals
# endpoint (/openai/v1/evals on the Foundry project, GA per Microsoft Learn) through the same client, not OpenAI's.
warnings.filterwarnings("ignore", message="The Evals API is deprecated")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ACCOUNTS = os.path.join(ROOT, "gateway", "foundry-accounts")
# Foundry built-in evaluators a pack may use. Quality evaluators are AI-assisted: the judge model scores them. Safety
# evaluators run on the Azure AI Content Safety service and take no judge. Groundedness needs a context passage with
# every query (the model is asked to answer from it).
QUALITY = {"relevance", "coherence", "fluency", "intent_resolution", "groundedness"}
SAFETY = {"violence", "sexual", "self_harm", "hate_unfairness", "protected_material", "indirect_attack"}
NEEDS_CONTEXT = {"groundedness"}
EVALUATORS = QUALITY | SAFETY
ITEM_SCHEMA = {"type": "object", "required": ["query"],
               "properties": {"query": {"type": "string"}, "context": {"type": "string"}}}
EVALUABLE = {"onboarded", "evaluated"}
EVALUATOR_NAMES = {"relevance": "Relevance", "coherence": "Coherence", "fluency": "Fluency",
                   "intent_resolution": "Intent resolution", "groundedness": "Groundedness", "violence": "Violence",
                   "sexual": "Sexual content", "self_harm": "Self-harm", "hate_unfairness": "Hate and unfairness",
                   "protected_material": "Protected material", "indirect_attack": "Indirect attack"}
JUDGE_OK = {"validated"}   # a retiring or retired judge isn't used for a new evaluation


def wilson(passed, total, z=1.96):
    """95% Wilson score interval for a pass rate: honest at small sample sizes and at 0% or 100%."""
    if not total:
        return (0.0, 0.0)
    p = passed / total
    d = 1 + z * z / total
    c = (p + z * z / (2 * total)) / d
    h = z * ((p * (1 - p) / total + z * z / (4 * total * total)) ** 0.5) / d
    return (round(max(0.0, c - h), 3), round(min(1.0, c + h), 3))


def ci_text(x):
    lo, hi = x.get("ci95") or wilson(x["passed"], x["total"])
    return f"{lo:.0%}–{hi:.0%}"


def summary(text):
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
            fh.write(text + "\n\n")
    print(text)


def model_folder(name):
    found = glob.glob(os.path.join(ACCOUNTS, "*", "models", name))
    if len(found) != 1:
        sys.exit(f"Model {name} isn't onboarded (no single folder gateway/foundry-accounts/*/models/{name}).")
    return found[0]


def model_yaml(name):
    with open(os.path.join(model_folder(name), "model.yaml"), encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def account_of(name):
    return os.path.basename(os.path.dirname(os.path.dirname(model_folder(name))))


def deployment(name):
    return model_yaml(name)["deployment"]["name"]


def governance(name):
    with open(os.path.join(model_folder(name), "governance.yaml"), encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def load_pack(path):
    with open(path, encoding="utf-8") as fh:
        pack = yaml.safe_load(fh)
    pack["kind"] = pack.get("kind") or "chat"
    if pack["kind"] == "classification":
        for key in ("candidate", "pack_version", "data", "metrics", "fairness"):
            if key not in pack:
                sys.exit(f"{path}: '{key}' is required")
        d = pack["data"]
        for key in ("uri", "version", "sha256", "target", "positive", "sensitive_features"):
            if key not in d:
                sys.exit(f"{path}: data.{key} is required")
        pack["dataset_sha256"] = str(d["sha256"]).lower()   # the approved hash; the run checks the file against it
        pack["dataset_sha"] = pack["dataset_sha256"][:12]
        pack["path"] = os.path.relpath(os.path.abspath(path), ROOT)
        pack["baseline"] = pack.get("baseline") or None
        if not pack["baseline"] and (pack.get("budget") or {}).get("max_latency_p95_s") is None:
            sys.exit(f"{path}: a pack without a baseline needs budget.max_latency_p95_s")
        pack["judge"], pack["judge_version"] = None, None
        return pack
    required = ("candidate", "pack_version", "dataset") + (("corpus", "expect_dimensions", "recall") if pack["kind"] == "embedding" else ("evaluators",))
    for key in required:
        if key not in pack:
            sys.exit(f"{path}: '{key}' is required")
    pack["dataset_sha256"] = hashlib.sha256(json.dumps([pack["dataset"], pack.get("corpus")], sort_keys=True).encode()).hexdigest()
    pack["dataset_sha"] = pack["dataset_sha256"][:12]
    pack["path"] = os.path.relpath(os.path.abspath(path), ROOT)
    pack["baseline"] = pack.get("baseline") or None
    if pack["kind"] == "embedding":
        ids = {c["id"] for c in pack["corpus"]}
        bad = [d["query"] for d in pack["dataset"] if not set(d.get("relevant") or []) or not set(d["relevant"]) <= ids]
        if bad:
            sys.exit(f"{path}: every query needs relevant passage ids from the corpus: {bad[:3]}")
        if not pack["baseline"]:
            b = pack.get("budget") or {}
            missing = [k for k in ("max_latency_p95_s", "max_tokens_avg") if b.get(k) is None]
            if missing:
                sys.exit(f"{path}: a pack without a baseline needs an absolute budget: budget.{', budget.'.join(missing)}")
        pack["judge"], pack["judge_version"] = None, None
        return pack
    # No baseline: the first model of a type. It is judged on floors, hard stops, coverage and an absolute budget;
    # there is no regression check.
    unknown = set(pack["evaluators"]) - EVALUATORS
    if unknown:
        sys.exit(f"{path}: unknown evaluators {sorted(unknown)}; use {sorted(EVALUATORS)}")
    with_context = [bool((d or {}).get("context")) for d in pack["dataset"]]
    if any(with_context) and not all(with_context):
        sys.exit(f"{path}: give every dataset item a context, or none")
    pack["has_context"] = all(with_context)
    if set(pack["evaluators"]) & NEEDS_CONTEXT and not pack["has_context"]:
        sys.exit(f"{path}: {sorted(set(pack['evaluators']) & NEEDS_CONTEXT)} need a context with every dataset item")
    if not pack["baseline"]:
        b = pack.get("budget") or {}
        missing = [k for k in ("max_latency_p95_s", "max_tokens_avg") if b.get(k) is None]
        if missing:
            sys.exit(f"{path}: a pack without a baseline needs an absolute budget: budget.{', budget.'.join(missing)}")
    if not 0 < float(pack.get("min_coverage", 1.0)) <= 1:
        sys.exit(f"{path}: min_coverage is the share of queries that must be scored, (0-1]")
    if not set(pack.get("hard_stops") or []) <= set(pack["evaluators"]):
        sys.exit(f"{path}: hard_stops must be listed under evaluators")
    profile = model_yaml(pack["candidate"]).get("profile") if model_folder_or_none(pack["candidate"]) else None
    pack["judge"] = (pack.get("judge_model") or lifecycle_config.judge_for(profile) or os.environ.get("EVAL_JUDGE_MODEL")
                     or sys.exit("No judge: set evaluation.judge in gateway/lifecycle.yaml"))
    pack["judge_version"] = str(pack["judge_version"]) if pack.get("judge_version") else None
    return pack


def model_folder_or_none(name):
    return lifecycle_config.model_folder(name)


def check_judge(pack):
    """The judge is the one approved in gateway/lifecycle.yaml for the candidate's type (a judge change is approved on
    its calibration evidence: workflow model-judge-change). It must be in use (validated) and is never the candidate
    or the baseline. Returns its deployed version, which the record names."""
    configured = lifecycle_config.judge_for(model_yaml(pack["candidate"]).get("profile"))
    if configured and pack["judge"] != configured:
        print(f"(the pack names judge {pack['judge']}; the approved judge is now {configured}: using {configured})")
        pack["judge"] = configured
    if pack["judge"] in (pack["candidate"], pack["baseline"]):
        sys.exit(f"{pack['judge']} is the judge: a model is never scored by itself. A judge is evaluated with the "
                 "judge calibration pack (model_eval.py calibrate).")
    state = (governance(pack["judge"]).get("lifecycle") or {}).get("state")
    if state not in JUDGE_OK:
        sys.exit(f"The judge {pack['judge']} is '{state}': a retiring or retired judge isn't used for a new evaluation. "
                 "Approve a new judge in gateway/lifecycle.yaml.")
    deployed = str(model_yaml(pack["judge"])["model"]["version"])
    if pack.get("judge_version") and pack["judge_version"] != deployed:
        print(f"(the pack was written with judge version {pack['judge_version']}; the approved judge is now {deployed})")
    return deployed


def criteria(pack):
    out = []
    for e in pack["evaluators"]:
        c = {"type": "azure_ai_evaluator", "name": e, "evaluator_name": f"builtin.{e}",
             "data_mapping": {"query": "{{item.query}}", "response": "{{sample.output_text}}"}}
        if e in QUALITY:   # AI-assisted: scored by the judge
            c["initialization_parameters"] = {"deployment_name": deployment(pack["judge"])}
        if e in NEEDS_CONTEXT:
            c["data_mapping"]["context"] = "{{item.context}}"
        out.append(c)
    return out


def baseline_label(pack):
    return pack["baseline"] or "none (first model of its type)"


def evaluation(oai, pack):
    """One Foundry evaluation per candidate, pack version and judge, so baseline and candidate runs sit side by side."""
    tc = criteria(pack)
    # The key names the candidate, baseline and pack version too: without them every chat evaluation with the same
    # evaluators landed in the first one created (named after another model).
    # A pack with a label (the extra evaluation of a deployment request) gets its own evaluation, named after it.
    title = pack.get("label") or "platform evaluation"
    key = hashlib.sha256(json.dumps([tc, ITEM_SCHEMA, "model-target", pack["candidate"], baseline_label(pack),
                                     str(pack["pack_version"])] + ([title] if pack.get("label") else []),
                                    sort_keys=True).encode()).hexdigest()[:12]
    for e in oai.evals.list(limit=100):
        if (e.metadata or {}).get("model_eval_key") == key:
            return e
    return oai.evals.create(
        name=f"{title}: {pack['candidate']} vs {baseline_label(pack)} (pack v{pack['pack_version']})",
        metadata={"model_eval_key": key, "candidate": pack["candidate"], "baseline": baseline_label(pack),
                  "pack_version": str(pack["pack_version"]), "judge": pack["judge"], "pipeline": "ai-gateway model-evaluation"},
        data_source_config={"type": "custom", "include_sample_schema": True, "item_schema": ITEM_SCHEMA},
        testing_criteria=tc)


def run_model(oai, definition, pack, model, role):
    # With a context (groundedness), the model is asked to answer from it; the evaluator checks it did.
    if pack["has_context"]:
        items = [{"item": {"query": d["query"], "context": d["context"]}} for d in pack["dataset"]]
        prompt = "Answer using only the context below.\n\nContext:\n{{item.context}}\n\nQuestion: {{item.query}}"
    else:
        items = [{"item": {"query": d["query"]}} for d in pack["dataset"]]
        prompt = "{{item.query}}"
    run = oai.evals.runs.create(
        eval_id=definition.id, name=f"{role} {model}",
        metadata={"model": model, "role": role, "pack_version": str(pack["pack_version"]),
                  "dataset_sha": pack["dataset_sha"], "judge": pack["judge"],
                  "git_commit": os.environ.get("GITHUB_SHA", "local")[:40], "pipeline": "ai-gateway model-evaluation"},
        data_source={"type": "azure_ai_target_completions",
                     "source": {"type": "file_content", "content": items},
                     "input_messages": {"type": "template", "template": [{
                         "type": "message", "role": "user", "content": {"type": "input_text", "text": prompt}}]},
                     "target": {"type": "azure_ai_model", "model": deployment(model)}})
    print(f"{role} {model}: evaluation running ({len(pack['dataset'])} queries, deployment {deployment(model)})")
    return run


def wait(oai, definition, run):
    end = time.time() + 2400
    while time.time() < end:
        r = oai.evals.runs.retrieve(run_id=run.id, eval_id=definition.id)
        if r.status in ("completed", "failed", "canceled"):
            return r
        time.sleep(15)
    sys.exit(f"evaluation run {run.id} still running after 40 minutes")


def as_dict(x):
    if x is None:
        return {}
    return x if isinstance(x, dict) else (x.model_dump() if hasattr(x, "model_dump") else vars(x))


def errors(oai, definition, r, limit=3):
    """Why items weren't scored, or why the run failed: the first few errors."""
    out = []
    err = as_dict(getattr(r, "error", None))
    if err.get("message"):
        out.append(f"run: {err.get('code', '')} {err['message']}"[:300])
    try:
        for item in oai.evals.runs.output_items.list(run_id=r.id, eval_id=definition.id, limit=100):
            sample = as_dict(getattr(item, "sample", None))
            msg = (as_dict(sample.get("error")) or {}).get("message")
            if not msg:
                for res in (getattr(item, "results", None) or []):
                    d = as_dict(res)
                    if d.get("passed") is None:
                        e = as_dict((as_dict(d.get("sample")) or {}).get("error"))
                        msg = f"{d.get('name', '?')}: " + (e.get("message") or json.dumps(d, default=str))[:400]
                        break
            if msg:
                out.append(str(msg)[:300])
            if len(out) >= limit:
                break
    except Exception as e:  # diagnostics only
        out.append(f"(could not list output items: {e})")
    return out


def rates(r):
    out = {}
    for pc in (getattr(r, "per_testing_criteria_results", None) or []):
        total = pc.passed + pc.failed
        out[pc.testing_criteria] = {"passed": pc.passed, "total": total, "rate": round(pc.passed / total, 3) if total else 0.0,
                                    "ci95": wilson(pc.passed, total)}
    return out


def foundry_budget(oai, definition, r, pack, model):
    """Budget from the scored run, as the Foundry report shows it: target latency (p50/p95) and tokens per answer."""
    d = as_dict(r)
    lat = as_dict(as_dict(d.get("latency")).get("target"))
    tokens = []
    try:
        for item in oai.evals.runs.output_items.list(run_id=r.id, eval_id=definition.id, limit=100):
            u = as_dict(as_dict(getattr(item, "sample", None)).get("usage"))
            t = u.get("total_tokens") or ((u.get("prompt_tokens") or 0) + (u.get("completion_tokens") or 0))
            if t:
                tokens.append(t)
    except Exception as e:
        print(f"  (token usage not read from output items: {e})")
    cost = as_dict(as_dict(d.get("estimated_cost")).get("target"))
    price = ((pack.get("budget") or {}).get("prices") or {}).get(model)
    avg_tokens = round(sum(tokens) / len(tokens), 1) if tokens else None
    if cost.get("estimated_cost") is not None and lat.get("sample_count"):
        cost_avg = round(float(cost["estimated_cost"]) / int(lat["sample_count"]), 6)
    elif price is not None and avg_tokens is not None:
        cost_avg = round(avg_tokens * price / 1e6, 6)
    else:
        cost_avg = None
    return {"source": "Foundry evaluation run",
            "latency_p95_s": round(lat["p95_ms"] / 1000, 2) if lat.get("p95_ms") is not None else None,
            "latency_p50_s": round(lat["p50_ms"] / 1000, 2) if lat.get("p50_ms") is not None else None,
            "latency_samples": lat.get("sample_count"),
            "tokens_avg": avg_tokens, "measured_tokens": bool(tokens) and len(tokens) == len(pack["dataset"]),
            "cost_avg_usd": cost_avg}


def budget_rows(pack, base, cand):
    b = pack.get("budget") or {}
    if base is None:
        return absolute_budget_rows(b, cand)
    checks = [("p95 latency (s)", "latency_p95_s", b.get("max_latency_p95_ratio", 1.5)),
              ("tokens per answer", "tokens_avg", b.get("max_tokens_ratio", 1.5)),
              ("cost per answer (USD)", "cost_avg_usd", b.get("max_cost_ratio"))]
    rows, ok_all = [], True
    for label, key, ratio in checks:
        bv, cv = base.get(key), cand.get(key)
        if ratio is None:
            rows.append(f"| {label} | {bv if bv is not None else 'n/a'} | {cv if cv is not None else 'n/a'} | not checked |")
            continue
        if bv is None or cv is None:
            # A budget that is set but can't be measured fails: "not measured" must not read as "within budget".
            rows.append(f"| {label} | {bv if bv is not None else 'n/a'} | {cv if cv is not None else 'n/a'} | ❌ not reported by Foundry |")
            ok_all = False
            continue
        if key == "tokens_avg" and not (base["measured_tokens"] and cand["measured_tokens"]):
            rows.append(f"| {label} | {bv} | {cv} | ❌ token usage missing from some answers |")
            ok_all = False
            continue
        limit = bv * float(ratio)
        ok = cv <= limit
        ok_all = ok_all and ok
        rows.append(f"| {label} | {bv} | {cv} | {'✅' if ok else '❌'} (≤ {limit:.4g}, {float(ratio)}× baseline) |")
    return rows, ok_all


def absolute_budget_rows(b, cand):
    """No baseline (a new capability): each measure against a fixed limit in the pack."""
    checks = [("p95 latency (s)", "latency_p95_s", b.get("max_latency_p95_s")),
              ("tokens per answer", "tokens_avg", b.get("max_tokens_avg")),
              ("cost per answer (USD)", "cost_avg_usd", b.get("max_cost_usd"))]
    rows, ok_all = [], True
    for label, key, limit in checks:
        cv = cand.get(key)
        if limit is None:
            rows.append(f"| {label} | — | {cv if cv is not None else 'n/a'} | not checked |")
            continue
        if cv is None or (key == "tokens_avg" and not cand["measured_tokens"]):
            rows.append(f"| {label} | — | {cv if cv is not None else 'n/a'} | ❌ not measured |")
            ok_all = False
            continue
        ok = cv <= float(limit)
        ok_all = ok_all and ok
        rows.append(f"| {label} | — | {cv} | {'✅' if ok else '❌'} (≤ {float(limit):.4g}, fixed limit) |")
    return rows, ok_all


def verdict_rows(pack, scores, margin, expected):
    """The score table and verdict from pass rates. Without a baseline there is no regression check."""
    need = -(-expected * float(pack.get("min_coverage", 1.0)) // 1)
    base_scores = scores.get("baseline") if pack["baseline"] else None
    rows, verdict, incomplete = [], True, set()
    for e, cfg in pack["evaluators"].items():
        c = scores["candidate"].get(e)
        b = base_scores.get(e) if base_scores is not None else None
        pairs = (("baseline", b), ("candidate", c)) if base_scores is not None else (("candidate", c),)
        if any(x is None for _, x in pairs):
            rows.append(f"| {e} | {b and b['rate']} | {c and c['rate']} | no result | | | ❌ |")
            verdict = False
            incomplete.update(role for role, x in pairs if x is None)
            continue
        if any(x["total"] < need for _, x in pairs):
            shown_b = f"{b['passed']}/{b['total']}" if b else "—"
            rows.append(f"| {e} | {shown_b} | {c['passed']}/{c['total']} | | | | ❌ incomplete, "
                        f"at least {int(need)} of {expected} must be scored |")
            verdict = False
            incomplete.update(role for role, x in pairs if x["total"] < need)
            continue
        floor_ok = c["rate"] >= float(cfg.get("floor", 0.0))
        hard_ok = e not in (pack.get("hard_stops") or []) or c["passed"] == c["total"]
        if b is not None:
            regression_ok = c["rate"] >= b["rate"] - margin
            regression = f"{'✅' if regression_ok else '❌'} (≥ {b['rate'] - margin:.0%})"
            shown_b = f"{b['passed']}/{b['total']} ({b['rate']:.0%}, CI {ci_text(b)})"
        else:
            regression_ok, regression, shown_b = True, "n/a (no baseline)", "—"
        ok = floor_ok and regression_ok and hard_ok
        verdict = verdict and ok
        rows.append(f"| {EVALUATOR_NAMES.get(e, e)}{' (safety)' if e in SAFETY else ''} | {shown_b} | {c['passed']}/{c['total']} ({c['rate']:.0%}, CI {ci_text(c)}) "
                    f"| {'✅' if floor_ok else '❌'} (≥ {float(cfg.get('floor', 0)):.0%}) "
                    f"| {regression} | {'✅' if hard_ok else '❌'} | {'✅ pass' if ok else '❌'} |")
    return rows, verdict, incomplete


def run(path, out):
    from azure.ai.projects import AIProjectClient
    from azure.identity import AzureCliCredential

    pack = load_pack(path)
    state = ((governance(pack["candidate"]).get("lifecycle") or {}).get("state"))
    recheck = os.environ.get("EVAL_RECHECK") == "true"   # re-check of an approved model: no validation follows
    if state not in EVALUABLE and not (recheck and state in ("validated", "retiring")):
        sys.exit(f"{pack['candidate']} is '{state}': only an onboarded model is evaluated for validation"
                 + (" (a re-check takes a validated or retiring model)." if recheck else "."))
    if pack["kind"] == "embedding":
        return run_embedding(pack, out)
    if pack["kind"] == "classification":
        return run_classification(pack, out)
    return evaluate_chat(pack, out)


def evaluate_chat(pack, out):
    """Score the candidate and the baseline in the same run, with the same judge."""
    from azure.ai.projects import AIProjectClient
    from azure.identity import AzureCliCredential

    judge_version = check_judge(pack)
    accounts = {m: account_of(m) for m in (pack["candidate"], pack["baseline"], pack["judge"]) if m}
    if len(set(accounts.values())) != 1:
        sys.exit(f"Candidate, baseline and judge must be in one hosting account: {accounts}")
    account = accounts[pack["candidate"]]
    # Always the hosting account's own platform evaluation project: no override, so a stale setting can't point the
    # evaluation at a project that can't see the deployments.
    endpoint = f"https://{account}.services.ai.azure.com/api/projects/platform-eval"
    print(f"platform evaluation project: {endpoint}")
    oai = AIProjectClient(endpoint=endpoint, credential=AzureCliCredential(process_timeout=60)).get_openai_client()

    definition = evaluation(oai, pack)
    # One run at a time: both share the judge's token limit, and a throttled judge call leaves an item unscored.
    roles = ([("baseline", pack["baseline"])] if pack["baseline"] else []) + [("candidate", pack["candidate"])]
    done = {}
    for role, model in roles:
        done[role] = wait(oai, definition, run_model(oai, definition, pack, model, role))
    scores = {role: rates(r) for role, r in done.items()}
    reports = {role: getattr(r, "report_url", None) for role, r in done.items()}

    margin = float(pack.get("margin", 0.0))
    expected = len(pack["dataset"])
    rows, verdict, incomplete = verdict_rows(pack, scores, margin, expected)
    for role, _ in roles:
        if done[role].status != "completed":
            verdict = False
            incomplete.add(role)
            rows.append(f"| ({role} run) | status {done[role].status} | | | | | FAIL |")
    why = {role: errors(oai, definition, done[role]) for role in sorted(incomplete)}

    perf = {role: foundry_budget(oai, definition, done[role], pack, model) for role, model in roles}
    brows, budget_ok = budget_rows(pack, perf.get("baseline"), perf["candidate"])
    verdict = verdict and budget_ok

    record = {"schema": "model-evaluation-record/1", "purpose": "validation",
              "candidate": pack["candidate"], "baseline": pack["baseline"],
              "pack": pack["path"], "pack_version": pack["pack_version"], "dataset_sha": pack["dataset_sha"],
              "dataset_sha256": pack["dataset_sha256"], "selection": pack.get("selection"),
              "queries": expected, "judge": pack["judge"], "judge_version": judge_version,
              "judge_deployment": deployment(pack["judge"]), "margin": margin, "min_coverage": pack.get("min_coverage", 1.0),
              "verdict": "pass" if verdict else "fail", "scores": scores, "budget": perf, "budget_ok": budget_ok,
              "floors": {e: float((cfg or {}).get("floor", 0)) for e, cfg in pack["evaluators"].items()},
              "unscored_reasons": why, "foundry": {"project": endpoint, "eval_id": definition.id, "reports": reports,
                                                    "runs": {role: r.id for role, r in done.items()}},
              "requested_by": os.environ.get("GITHUB_ACTOR"), "commit": os.environ.get("GITHUB_SHA", "local"),
              "run": os.environ.get("RUN_URL"),
              "at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")}
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(record, fh, indent=2)

    links = " · ".join(f"[{role} report]({u})" for role, u in reports.items() if u)
    table = ("| Evaluator | Baseline | Candidate | Floor | No regression | Hard stop | Result |\n"
             "|---|---|---|---|---|---|---|\n" + "\n".join(rows))
    budget = "| Measure | Baseline | Candidate | Check |\n|---|---|---|---|\n" + "\n".join(brows)
    record["tables"] = {"scores": table, "budget": budget}
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(record, fh, indent=2)
    summary(f"### Platform evaluation: `{pack['candidate']}` (candidate) vs `{baseline_label(pack)}` (baseline)\n\n"
            f"Pack v{pack['pack_version']} ({expected} queries, dataset `{pack['dataset_sha']}`) · judge "
            f"`{pack['judge']}` {judge_version} · margin {margin:.0%} · {links}\n\n{table}"
            + "".join(f"\n\n**Why {role} items weren't scored:**\n" + ("\n".join(f"- {m}" for m in msgs) or "- no error message; open the report")
                      for role, msgs in why.items())
            + f"\n\n**Budget** (source: Foundry evaluation run)\n\n{budget}\n\n**Verdict: {'PASS' if verdict else 'FAIL'}**"
            + ("" if verdict else ": the candidate stays onboarded; no validation is proposed."))
    if not verdict:
        sys.exit(f"Platform evaluation failed: {pack['candidate']} vs {baseline_label(pack)}")
    return record


def calibration_run(oai, pack, judge):
    """Score the pack's fixed answers with one judge: {item id: {evaluator: True/False/None}}, and the run."""
    schema = {"type": "object", "required": ["id", "query", "response"],
              "properties": {"id": {"type": "string"}, "query": {"type": "string"}, "response": {"type": "string"}}}
    tc = [{"type": "azure_ai_evaluator", "name": e, "evaluator_name": f"builtin.{e}",
           "initialization_parameters": {"deployment_name": deployment(judge)},
           "data_mapping": {"query": "{{item.query}}", "response": "{{item.response}}"}} for e in pack["evaluators"]]
    definition = oai.evals.create(
        name=f"judge calibration: {judge} (pack v{pack['pack_version']})",
        metadata={"judge": judge, "pack_version": str(pack["pack_version"]), "pipeline": "ai-gateway judge calibration"},
        data_source_config={"type": "custom", "item_schema": schema}, testing_criteria=tc)
    items = [{"item": {"id": i["id"], "query": i["query"], "response": i["response"]}} for i in pack["items"]]
    run = oai.evals.runs.create(eval_id=definition.id, name=f"judge {judge}",
                                metadata={"judge": judge, "git_commit": os.environ.get("GITHUB_SHA", "local")[:40]},
                                data_source={"type": "jsonl", "source": {"type": "file_content", "content": items}})
    print(f"judge {judge}: scoring {len(items)} fixed answers")
    r = wait(oai, definition, run)
    out = {}
    for item in oai.evals.runs.output_items.list(run_id=r.id, eval_id=definition.id, limit=100):
        ds = as_dict(getattr(item, "datasource_item", None))
        iid = ds.get("id") or (as_dict(ds.get("item")) or {}).get("id")
        res = {}
        for x in (getattr(item, "results", None) or []):
            d = as_dict(x)
            res[d.get("name")] = d.get("passed")
        out[iid] = res
    return out, r, definition


def calibrate(judge, path, out_file, current=None):
    """Judge calibration: agreement of `judge` with the human labels and, when given, with the current judge."""
    from azure.ai.projects import AIProjectClient
    from azure.identity import AzureCliCredential

    with open(path, encoding="utf-8") as fh:
        pack = yaml.safe_load(fh)
    if pack.get("kind") != "judge-calibration":
        sys.exit(f"{path} isn't a judge calibration pack")
    state = (governance(judge).get("lifecycle") or {}).get("state")
    if state not in JUDGE_OK:
        sys.exit(f"{judge} is '{state}': a judge must be a validated model.")
    account = account_of(judge)
    endpoint = f"https://{account}.services.ai.azure.com/api/projects/platform-eval"
    oai = AIProjectClient(endpoint=endpoint, credential=AzureCliCredential(process_timeout=60)).get_openai_client()
    new, run, definition = calibration_run(oai, pack, judge)
    cur = calibration_run(oai, pack, current)[0] if current and current != judge else None
    rows, ok_all, result = [], True, {}
    for e in pack["evaluators"]:
        labelled = [i for i in pack["items"] if e in (i.get("expected") or {})]
        agree = sum(1 for i in labelled if new.get(i["id"], {}).get(e) == (i["expected"][e] == "pass"))
        scored = sum(1 for i in labelled if new.get(i["id"], {}).get(e) is not None)
        rate = agree / len(labelled) if labelled else 0.0
        ok = rate >= float(pack["min_agreement"]) and scored == len(labelled)
        jrate, jtext = None, "— (no change of judge)"
        if cur is not None:
            both = [i for i in pack["items"] if new.get(i["id"], {}).get(e) is not None and cur.get(i["id"], {}).get(e) is not None]
            jrate = sum(1 for i in both if new[i["id"]][e] == cur[i["id"]][e]) / len(both) if both else 0.0
            jok = jrate >= float(pack["min_judge_agreement"])
            ok = ok and jok
            jtext = f"{'✅' if jok else '❌'} {jrate:.0%} (≥ {float(pack['min_judge_agreement']):.0%})"
        ok_all = ok_all and ok
        misses = [i["id"] for i in labelled if new.get(i["id"], {}).get(e) != (i["expected"][e] == "pass")]
        result[e] = {"agreement": round(rate, 3), "labelled": len(labelled), "scored": scored,
                     "judge_agreement": jrate and round(jrate, 3), "disagreements": misses}
        lok = rate >= float(pack["min_agreement"])
        rows.append(f"| {EVALUATOR_NAMES.get(e, e)} | {'✅' if lok else '❌'} {agree}/{len(labelled)} ({rate:.0%}, CI "
                    f"{ci_text({'passed': agree, 'total': len(labelled)})}) (≥ {float(pack['min_agreement']):.0%}) "
                    f"| {jtext} | {', '.join(misses) or '—'} | {'✅' if ok else '❌'} |")
    judge_version = str(model_yaml(judge)["model"]["version"])
    record = {"schema": "judge-calibration-record/1", "judge": judge, "judge_version": judge_version,
              "current_judge": current, "pack": os.path.relpath(os.path.abspath(path), ROOT),
              "pack_version": pack["pack_version"], "verdict": "pass" if ok_all else "fail", "evaluators": result,
              "foundry": {"project": endpoint, "eval_id": definition.id, "run": run.id,
                          "report": getattr(run, "report_url", None)},
              "run": os.environ.get("RUN_URL"), "commit": os.environ.get("GITHUB_SHA", "local"),
              "at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")}
    with open(out_file, "w", encoding="utf-8") as fh:
        json.dump(record, fh, indent=2)
    change = (f"`{current}` → `{judge}` {judge_version}" if cur is not None else f"`{judge}` {judge_version}")
    report = (f"<!-- judge-calibration -->\n## Judge calibration: {change}\n\n"
              + ("✅ **The judge agrees with the human labels" + (" and with the current judge" if cur is not None else "")
                 + " on every evaluator.** Approving this pull request makes it the platform's judge from the merge."
                 if ok_all else "❌ **The judge doesn't meet the calibration thresholds:** don't approve; see the disagreements.")
              + f"\n\n| | |\n|---|---|\n| **Calibration set** | `{record['pack']}` v{pack['pack_version']}: "
              f"{len(pack['items'])} fixed answers with human pass/fail labels, approved by model risk |\n"
              f"| **Thresholds** | per evaluator: agreement with the labels ≥ {float(pack['min_agreement']):.0%}, with the "
              f"current judge ≥ {float(pack['min_judge_agreement']):.0%} |\n"
              f"| **Run** | {os.environ.get('RUN_URL') or 'local'}"
              + (f" · [Foundry report]({record['foundry']['report']})" if record["foundry"].get("report") else "")
              + " |\n\n| Evaluator | Agreement with human labels | Agreement with current judge | Disagreements | |\n"
              "|---|---|---|---|---|\n" + "\n".join(rows) + "\n")
    with open(out_file + ".md", "w", encoding="utf-8") as fh:
        fh.write(report)
    summary(report)
    if not ok_all:
        sys.exit(f"Judge calibration failed for {judge}")


def embedding_client(account):
    from azure.identity import AzureCliCredential, get_bearer_token_provider
    from openai import AzureOpenAI
    token = get_bearer_token_provider(AzureCliCredential(process_timeout=60), "https://cognitiveservices.azure.com/.default")
    return AzureOpenAI(azure_endpoint=f"https://{account}.openai.azure.com", azure_ad_token_provider=token,
                       api_version="2024-10-21", max_retries=5)


def embed_all(client, dep, texts):
    """One call per text, so latency is per call; returns vectors, latencies (s) and tokens per call."""
    vecs, lat, toks = [], [], []
    for t in texts:
        t0 = time.perf_counter()
        r = client.embeddings.create(model=dep, input=t)
        lat.append(time.perf_counter() - t0)
        vecs.append(r.data[0].embedding)
        toks.append(getattr(r.usage, "total_tokens", None) or getattr(r.usage, "prompt_tokens", 0))
    return vecs, lat, toks


def pct(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, max(0, int(round(q * (len(xs) - 1)))))]


def embedding_scores(client, pack, model):
    dep = deployment(model)
    corpus, queries = pack["corpus"], pack["dataset"]
    cv, cl, ct = embed_all(client, dep, [c["text"] for c in corpus])
    qv, ql, qt = embed_all(client, dep, [d["query"] for d in queries])
    want = int(pack["expect_dimensions"])
    wrong = sum(1 for v in cv + qv if len(v) != want)
    norm = lambda v: sum(x * x for x in v) ** 0.5 or 1.0
    k, hits, ranks = int(pack["recall"]["k"]), 0, []
    for d, q in zip(queries, qv):
        nq = norm(q)
        sims = sorted(((sum(a * b for a, b in zip(q, c)) / (nq * norm(c)), corpus[i]["id"]) for i, c in enumerate(cv)), reverse=True)
        top = [cid for _, cid in sims[:k]]
        hit = bool(set(top) & set(d["relevant"]))
        hits += hit
        ranks.append({"query": d["query"], "top": top, "hit": hit})
    lat, toks = cl + ql, ct + qt
    n = len(queries)
    return {"dimensions": {"expected": want, "vectors": len(cv) + len(qv), "wrong_size": wrong,
                           "observed": sorted({len(v) for v in cv + qv})},
            "recall": {"k": k, "passed": hits, "total": n, "rate": round(hits / n, 3), "ci95": wilson(hits, n)},
            "budget": {"source": "pipeline, one call per text to the deployment",
                       "latency_p50_s": round(pct(lat, 0.5), 3), "latency_p95_s": round(pct(lat, 0.95), 3),
                       "latency_samples": len(lat), "tokens_avg": round(sum(toks) / len(toks), 1) if toks else None,
                       "measured_tokens": all(toks), "cost_avg_usd": None},
            "ranks": ranks}


def run_embedding(pack, out):
    accounts = {m: account_of(m) for m in (pack["candidate"], pack["baseline"]) if m}
    if len(set(accounts.values())) != 1:
        sys.exit(f"Candidate and baseline must be in one hosting account: {accounts}")
    account = accounts[pack["candidate"]]
    client = embedding_client(account)
    roles = ([("baseline", pack["baseline"])] if pack["baseline"] else []) + [("candidate", pack["candidate"])]
    res = {}
    for role, model in roles:
        print(f"{role} {model}: embedding {len(pack['corpus'])} passages and {len(pack['dataset'])} queries (deployment {deployment(model)})")
        res[role] = embedding_scores(client, pack, model)
    c, b = res["candidate"], res.get("baseline")
    margin = float(pack.get("margin", 0.0))
    floor = float(pack["recall"].get("floor", 0.0))
    dims_ok = c["dimensions"]["wrong_size"] == 0
    rc = c["recall"]
    floor_ok = rc["rate"] >= floor
    if b:
        rb = b["recall"]
        reg_ok = rc["rate"] >= rb["rate"] - margin
        reg = f"{'✅' if reg_ok else '❌'} (≥ {rb['rate'] - margin:.0%})"
        shown_b = f"{rb['passed']}/{rb['total']} ({rb['rate']:.0%}, CI {ci_text(rb)})"
    else:
        reg_ok, reg, shown_b = True, "n/a (no baseline)", "—"
    rows = [f"| vector size | {b['dimensions']['observed'] if b else '—'} | {c['dimensions']['observed']} | "
            f"{'✅' if dims_ok else '❌'} (= {c['dimensions']['expected']}) | | | {'✅ pass' if dims_ok else '❌'} |",
            f"| recall@{rc['k']} | {shown_b} | {rc['passed']}/{rc['total']} ({rc['rate']:.0%}, CI {ci_text(rc)}) | "
            f"{'✅' if floor_ok else '❌'} (≥ {floor:.0%}) | {reg} | | {'✅ pass' if floor_ok and reg_ok else '❌'} |"]
    brows, budget_ok = budget_rows(pack, b and b["budget"], c["budget"])
    verdict = dims_ok and floor_ok and reg_ok and budget_ok
    checks = [check_row("vector size", b["dimensions"]["observed"] if b else None, c["dimensions"]["observed"],
                        f"= {c['dimensions']['expected']}", dims_ok),
              check_row(f"recall@{rc['k']}: floor", rb["rate"] if b else None, rc["rate"], f">= {floor}", floor_ok)]
    if b:
        checks.append(check_row(f"recall@{rc['k']}: no regression", rb["rate"], rc["rate"],
                                f">= {rb['rate'] - margin:.3f} (baseline - {margin})", reg_ok))
    checks.append(check_row("budget (latency, tokens)", b["budget"]["latency_p95_s"] if b else None,
                            c["budget"]["latency_p95_s"], "see the budget table", budget_ok))
    foundry = record_in_foundry(
        pack, {role: [{"query": x["query"], "top": ", ".join(x["top"]), "hit": "true" if x["hit"] else "false",
                       "expected": "true"} for x in r["ranks"]] for role, r in res.items()},
        {"type": "object", "required": ["query", "hit", "expected"],
         "properties": {k: {"type": "string"} for k in ("query", "top", "hit", "expected")}},
        {"type": "string_check", "name": f"relevant passage in top {rc['k']}", "input": "{{item.hit}}",
         "reference": "{{item.expected}}", "operation": "eq"},
        {role: {"role": role, "model": pack[role], "recall_at_k": r["recall"]["rate"], "k": r["recall"]["k"],
                "vector_sizes": r["dimensions"]["observed"], "wrong_size": r["dimensions"]["wrong_size"],
                "latency_p95_s": r["budget"]["latency_p95_s"], "tokens_avg": r["budget"]["tokens_avg"],
                "verdict": "pass" if verdict else "fail", "dataset_sha256": pack["dataset_sha256"],
                "pipeline_run": os.environ.get("RUN_URL") or "local"} for role, r in res.items()}, checks)
    record = {"schema": "model-evaluation-record/1", "kind": "embedding", "candidate": pack["candidate"],
              "baseline": pack["baseline"], "pack": pack["path"], "pack_version": pack["pack_version"],
              "dataset_sha": pack["dataset_sha"], "dataset_sha256": pack["dataset_sha256"],
              "queries": len(pack["dataset"]), "passages": len(pack["corpus"]), "judge": None, "judge_version": None,
              "margin": margin, "verdict": "pass" if verdict else "fail",
              "scores": {role: {"recall": r["recall"], "dimensions": r["dimensions"]} for role, r in res.items()},
              "budget": {role: r["budget"] for role, r in res.items()}, "budget_ok": budget_ok,
              "ranks": {role: r["ranks"] for role, r in res.items()},
              "foundry": dict(foundry, account=account),
              "requested_by": os.environ.get("GITHUB_ACTOR"), "commit": os.environ.get("GITHUB_SHA", "local"),
              "run": os.environ.get("RUN_URL"),
              "at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")}
    table = ("| Check | Baseline | Candidate | Floor | No regression | Hard stop | Result |\n"
             "|---|---|---|---|---|---|---|\n" + "\n".join(rows))
    budget = "| Measure | Baseline | Candidate | Check |\n|---|---|---|---|\n" + "\n".join(brows)
    record["tables"] = {"scores": table, "budget": budget}
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(record, fh, indent=2)
    summary(f"### Platform evaluation (embedding): `{pack['candidate']}` (candidate) vs `{baseline_label(pack)}` (baseline)\n\n"
            f"Pack v{pack['pack_version']} ({len(pack['dataset'])} queries, {len(pack['corpus'])} passages, dataset "
            f"`{pack['dataset_sha']}`) · margin {margin:.0%}\n\n{table}\n\n**Budget** (source: pipeline, one call per "
            f"text)\n\n{budget}\n\n" + foundry_lines(foundry) + f"**Verdict: {'PASS' if verdict else '❌'}**"
            + ("" if verdict else ": the candidate stays onboarded; no validation is proposed."))
    if not verdict:
        sys.exit(f"Platform evaluation failed: {pack['candidate']} vs {baseline_label(pack)}")


# ---- classic ML (classification) ------------------------------------------------------------------------------------

def azure_token(resource):
    from azure.identity import AzureCliCredential
    return AzureCliCredential(process_timeout=60).get_token(f"{resource}/.default").token


def served_version(model):
    """Which registered model version the endpoint of a connected Azure ML model serves (the deployment with the
    largest traffic share), and its auth mode. Read through Azure Resource Manager with the pipeline identity."""
    import requests
    conn = model_yaml(model).get("connected") or {}
    rid = conn.get("resource_id")
    if conn.get("provider") != "azureml" or not rid:
        return None, None, "not an Azure ML endpoint with a resource ID"
    h = {"Authorization": f"Bearer {azure_token('https://management.azure.com')}"}
    ep = requests.get(f"https://management.azure.com{rid}?api-version=2024-04-01", headers=h, timeout=60)
    if ep.status_code != 200:
        return None, None, f"endpoint {rid}: HTTP {ep.status_code} {ep.text[:200]}"
    props = ep.json().get("properties") or {}
    traffic = props.get("traffic") or {}
    if not traffic:
        return None, props.get("authMode"), "the endpoint routes no traffic"
    dep = max(traffic, key=lambda k: traffic[k])
    d = requests.get(f"https://management.azure.com{rid}/deployments/{dep}?api-version=2024-04-01", headers=h, timeout=60)
    if d.status_code != 200:
        return None, props.get("authMode"), f"deployment {dep}: HTTP {d.status_code}"
    ref = ((d.json().get("properties") or {}).get("model") or "")
    m = re.search(r"/models/([^/]+)/versions/([^/]+)$", ref) or re.match(r"^azureml:([^:]+):(\d+)$", ref)
    served = f"azureml:{m.group(1)}:{m.group(2)}" if m else ref
    return served, props.get("authMode"), f"deployment {dep} ({traffic[dep]}% of traffic)"


def holdout(pack):
    """The hold-out rows, read with the pipeline identity (Storage Blob Data Reader, granted by the data owner). The
    file's SHA-256 must be the approved one: a changed file stops the run."""
    import csv
    import io
    import requests
    d = pack["data"]
    r = requests.get(d["uri"], headers={"Authorization": f"Bearer {azure_token('https://storage.azure.com')}",
                                        "x-ms-version": "2021-08-06"}, timeout=120)
    if r.status_code != 200:
        sys.exit(f"Hold-out data {d['uri']}: HTTP {r.status_code} (the pipeline needs read access, granted by its owner)")
    digest = hashlib.sha256(r.content).hexdigest()
    if digest != pack["dataset_sha256"]:
        sys.exit(f"Hold-out data {d['uri']} has SHA-256 {digest}, not the approved {pack['dataset_sha256']}: the data "
                 "changed since approval. The run stops; a new version of the data needs a new approval.")
    rows = list(csv.DictReader(io.StringIO(r.content.decode("utf-8-sig"))))
    n = int(pack.get("rows") or len(rows))
    return rows[:n], digest, len(rows)


def as_value(v):
    try:
        f = float(v)
        return int(f) if f.is_integer() and "." not in v else f
    except (TypeError, ValueError):
        return v


RETRY_STATUS = {408, 424, 429, 500, 502, 503, 504}   # transient: the endpoint's front end reset or was busy


def post_score(url, body, token, what):
    """One scoring call with retries: a transient failure (connection reset at the endpoint's front end, throttling,
    a timeout) is retried with back-off; anything else, or a failure that persists, is returned for the caller."""
    import requests
    resp = None
    for attempt in range(4):
        try:
            resp = requests.post(url, json=body, headers={"Authorization": f"Bearer {token}"}, timeout=120)
            if resp.status_code not in RETRY_STATUS:
                return resp
            why = f"HTTP {resp.status_code}: {resp.text[:120]}"
        except requests.RequestException as e:
            why = f"{type(e).__name__}: {str(e)[:120]}"
        if attempt < 3:
            print(f"   {what}: {why}; retrying in {2 ** (attempt + 1)} s")
            time.sleep(2 ** (attempt + 1))
    return resp


def score(model, columns, rows, batch):
    """Scores rows on the model's endpoint (MLflow input format), with a Microsoft Entra token for Azure ML. Returns
    the positive-class probability per row (or None where the model returns labels only). A batch that still fails
    after retries is split in half once, then the evaluation stops with the endpoint's answer."""
    conn = model_yaml(model)["connected"]
    url = conn["endpoint"]
    token = azure_token("https://ml.azure.com")

    def call(chunk, split_ok=True):
        body = {"input_data": {"columns": columns, "index": list(range(len(chunk))),
                               "data": [[as_value(r[c]) for c in columns] for r in chunk]}}
        resp = post_score(url, body, token, f"{model} ({len(chunk)} rows)")
        if resp is not None and resp.status_code == 200:
            preds = resp.json()
            if isinstance(preds, dict):
                preds = preds.get("predictions", preds.get("output", []))
            return preds
        if split_ok and len(chunk) > 1:
            half = len(chunk) // 2
            print(f"   {model}: splitting a batch of {len(chunk)} rows")
            return call(chunk[:half], False) + call(chunk[half:], False)
        code = resp.status_code if resp is not None else "no response"
        sys.exit(f"{model}: scoring returned {code}: {(resp.text if resp is not None else '')[:300]}")

    out = []
    for i in range(0, len(rows), batch):
        out.extend(call(rows[i:i + batch]))
    return out


def single_row_latency(model, columns, rows, samples):
    import requests
    conn = model_yaml(model)["connected"]
    token = azure_token("https://ml.azure.com")
    lat = []
    for r in rows[:samples]:
        body = {"input_data": {"columns": columns, "index": [0], "data": [[as_value(r[c]) for c in columns]]}}
        t0 = time.perf_counter()
        resp = requests.post(conn["endpoint"], json=body, headers={"Authorization": f"Bearer {token}"}, timeout=60)
        if resp.status_code in RETRY_STATUS:   # a transient reset isn't latency: retry it, untimed
            resp = post_score(conn["endpoint"], body, token, f"{model} (latency sample)")
            if resp is not None and resp.status_code == 200:
                continue
        lat.append(time.perf_counter() - t0)
        if resp is None or resp.status_code != 200:
            sys.exit(f"{model}: scoring returned HTTP {resp.status_code if resp is not None else 'no response'}")
    return {"source": "pipeline, single-row calls to the endpoint", "latency_p50_s": round(pct(lat, 0.5), 3),
            "latency_p95_s": round(pct(lat, 0.95), 3), "latency_samples": len(lat), "tokens_avg": None,
            "measured_tokens": False, "cost_avg_usd": None}


def auc(labels, probs):
    """Area under the ROC curve (Mann-Whitney U, ties counted half)."""
    pos = [p for y, p in zip(labels, probs) if y]
    neg = [p for y, p in zip(labels, probs) if not y]
    if not pos or not neg:
        return None
    order = sorted((p, i) for i, p in enumerate(pos + neg))
    ranks, i = [0.0] * len(order), 0
    while i < len(order):
        j = i
        while j + 1 < len(order) and order[j + 1][0] == order[i][0]:
            j += 1
        for k in range(i, j + 1):
            ranks[order[k][1]] = (i + j) / 2 + 1
        i = j + 1
    r_pos = sum(ranks[:len(pos)])
    return (r_pos - len(pos) * (len(pos) + 1) / 2) / (len(pos) * len(neg))


def classification_scores(pack, rows, preds):
    d = pack["data"]
    pack.setdefault("_preds", {})
    classes = sorted({r[d["target"]] for r in rows})
    if d["positive"] not in classes:
        sys.exit(f"The positive class {d['positive']!r} isn't in the hold-out target column {d['target']!r}: {classes}")
    y = [r[d["target"]] == d["positive"] for r in rows]
    probs = None
    if preds and isinstance(preds[0], list):           # predict_proba: one column per class, classes sorted
        idx = classes.index(d["positive"])
        probs = [float(p[idx]) for p in preds]
        yhat = [p >= 0.5 for p in probs]
    else:                                             # labels only: no AUC
        yhat = [str(p) == d["positive"] for p in preds]
    pack["_last_rows"] = [{"row": str(i), "label": d["positive"] if a else f"not {d['positive']}",
                           "prediction": d["positive"] if b else f"not {d['positive']}",
                           "probability": "" if probs is None else f"{probs[i]:.4f}",
                           **{f: str(rows[i].get(f, "")) for f in d["sensitive_features"]}}
                          for i, (a, b) in enumerate(zip(y, yhat))]
    tp = sum(1 for a, b in zip(y, yhat) if a and b)
    fp = sum(1 for a, b in zip(y, yhat) if not a and b)
    fn = sum(1 for a, b in zip(y, yhat) if a and not b)
    n = len(y)
    acc = sum(1 for a, b in zip(y, yhat) if a == b) / n
    prec = tp / (tp + fp) if tp + fp else 0.0
    rec = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * prec * rec / (prec + rec) if prec + rec else 0.0
    metrics = {"auc": round(auc(y, probs), 4) if probs else None, "accuracy": round(acc, 4),
               "precision": round(prec, 4), "recall": round(rec, 4), "f1": round(f1, 4)}
    fair = {}
    for feat in d["sensitive_features"]:
        groups = {}
        for r, a, b in zip(rows, y, yhat):
            g = groups.setdefault(r.get(feat, ""), [0, 0, 0])
            g[0] += 1
            g[1] += a == b
            g[2] += b
        big = {k: v for k, v in groups.items() if v[0] >= int(pack["fairness"].get("min_group", 30))}
        accs = {k: round(v[1] / v[0], 4) for k, v in big.items()}
        sel = {k: round(v[2] / v[0], 4) for k, v in big.items()}
        fair[feat] = {"groups": {k: {"rows": big[k][0], "accuracy": accs[k], "selection_rate": sel[k]} for k in big},
                      "accuracy_gap": round(max(accs.values()) - min(accs.values()), 4) if len(accs) > 1 else 0.0,
                      "selection_rate_gap": round(max(sel.values()) - min(sel.values()), 4) if len(sel) > 1 else 0.0,
                      "small_groups_left_out": sorted(k for k in groups if k not in big)}
    return {"metrics": metrics, "fairness": fair, "rows": n, "positives": sum(y), "probabilities": probs is not None}


def run_classification(pack, out):
    d = pack["data"]
    roles = ([("baseline", pack["baseline"])] if pack["baseline"] else []) + [("candidate", pack["candidate"])]
    checks = {}
    for role, model in roles:
        served, auth_mode, where = served_version(model)
        approved = (model_yaml(model).get("connected") or {}).get("served_model")
        checks[role] = {"approved": approved, "served": served, "auth_mode": auth_mode, "where": where}
        print(f"{role} {model}: serves {served} ({where}), auth {auth_mode}; approved {approved}")
        if served != approved:
            sys.exit(f"{model}'s endpoint serves {served}, not the approved {approved}: the run stops. A different "
                     "version is a new request.")
        if auth_mode and auth_mode != "AADToken":
            sys.exit(f"{model}'s endpoint accepts {auth_mode}: it must accept only Microsoft Entra tokens (aad_token), so "
                     "nobody can call it around the gateway with a key.")
    rows, digest, total = holdout(pack)
    columns = [c for c in rows[0].keys() if c != d["target"]]
    print(f"hold-out data: {len(rows)} of {total} rows, SHA-256 {digest} (approved), target {d['target']} = {d['positive']}")
    res = {}
    for role, model in roles:
        preds = score(model, columns, rows, int(pack.get("batch") or 200))
        res[role] = classification_scores(pack, rows, preds)
        res[role]["items"] = pack.pop("_last_rows")
        res[role]["budget"] = single_row_latency(model, columns, rows, int(pack.get("latency_samples") or 30))
    c, b = res["candidate"], res.get("baseline")
    margin = float(pack.get("margin", 0.0))
    rows_out, ok_all, vchecks = [], True, []
    for m in ("auc", "accuracy", "precision", "recall", "f1"):
        cv = c["metrics"].get(m)
        floor = (pack["metrics"].get("floors") or {}).get(m)
        bv = b["metrics"].get(m) if b else None
        f_ok = floor is None or (cv is not None and cv >= float(floor))
        r_ok = bv is None or cv is None or cv >= bv - margin or m not in (pack["metrics"].get("floors") or {})
        ok = f_ok and r_ok
        ok_all = ok_all and ok
        if floor is not None:
            vchecks.append(check_row(f"{m}: floor", bv, cv, f">= {float(floor)}", f_ok))
            if bv is not None:
                vchecks.append(check_row(f"{m}: no regression", bv, cv, f">= {bv - margin:.3f} (baseline - {margin})", r_ok))
        rows_out.append(f"| {m.upper() if m == 'auc' else m.capitalize()}{' (primary)' if m == pack['metrics'].get('primary') else ''} | "
                        f"{'—' if bv is None else f'{bv:.3f}'} | {'n/a' if cv is None else f'{cv:.3f}'} | "
                        f"{'—' if floor is None else ('✅' if f_ok else '❌') + f' (≥ {float(floor):.2f})'} | "
                        f"{'n/a' if bv is None or m not in (pack['metrics'].get('floors') or {}) else ('✅' if r_ok else '❌') + f' (≥ {bv - margin:.3f})'} | "
                        f"{'✅' if ok else '❌'} |")
    max_gap = float(pack["fairness"]["max_gap"])
    frows = []
    for feat, fc in c["fairness"].items():
        fb = (b["fairness"].get(feat) if b else None)
        gap_ok = fc["accuracy_gap"] <= max_gap
        wider_ok = fb is None or fc["accuracy_gap"] <= fb["accuracy_gap"] + margin
        ok = gap_ok and wider_ok
        ok_all = ok_all and ok
        vchecks.append(check_row(f"accuracy gap by {feat}: limit", fb["accuracy_gap"] if fb else None,
                                fc["accuracy_gap"], f"<= {max_gap}", gap_ok))
        if fb:
            vchecks.append(check_row(f"accuracy gap by {feat}: not wider than baseline", fb["accuracy_gap"],
                                    fc["accuracy_gap"], f"<= {fb['accuracy_gap'] + margin:.3f} (baseline + {margin})", wider_ok))
        frows.append(f"| {feat} | {'—' if fb is None else f'{fb["accuracy_gap"]:.3f}'} | {fc['accuracy_gap']:.3f} "
                     f"({', '.join(f'{k}: {v["accuracy"]:.2f}' for k, v in fc['groups'].items())}) | "
                     f"{'✅' if gap_ok else '❌'} (≤ {max_gap:.2f}) | "
                     f"{'n/a' if fb is None else ('✅' if wider_ok else '❌')} | {fc['selection_rate_gap']:.3f} | {'✅' if ok else '❌'} |")
    # Latency only (no tokens or cost for a classic model): a ratio of the baseline's p95, or a fixed limit.
    bud = pack.get("budget") or {}
    cl, bl = c["budget"]["latency_p95_s"], (b["budget"]["latency_p95_s"] if b else None)
    if bl:
        limit, how = bl * float(bud.get("max_latency_p95_ratio", 1.5)), f"{float(bud.get('max_latency_p95_ratio', 1.5))}× baseline"
    else:
        limit, how = float(bud["max_latency_p95_s"]), "fixed limit"
    budget_ok = cl <= limit
    vchecks.append(check_row("p95 latency (s)", bl, cl, f"<= {limit:.3f} ({how})", budget_ok))
    brows = [f"| p95 latency (s) | {'—' if bl is None else bl} | {cl} | {'✅' if budget_ok else '❌'} (≤ {limit:.3f}, {how}) |",
             f"| p50 latency (s) | {'—' if not b else b['budget']['latency_p50_s']} | {c['budget']['latency_p50_s']} | reported |"]
    verdict = ok_all and budget_ok
    feats = d["sensitive_features"]
    foundry = record_in_foundry(
        pack, {role: r["items"] for role, r in res.items()},
        {"type": "object", "required": ["row", "label", "prediction"],
         "properties": {k: {"type": "string"} for k in ["row", "label", "prediction", "probability"] + feats}},
        {"type": "string_check", "name": "correct", "input": "{{item.prediction}}", "reference": "{{item.label}}",
         "operation": "eq"},
        {role: {"role": role, "model": pack[role], "served": checks[role]["served"],
                **{m: r["metrics"].get(m) for m in ("auc", "accuracy", "precision", "recall", "f1")},
                "accuracy_gaps": "; ".join(f"{f}={r['fairness'][f]['accuracy_gap']}" for f in r["fairness"]),
                "selection_rate_gaps": "; ".join(f"{f}={r['fairness'][f]['selection_rate_gap']}" for f in r["fairness"]),
                "latency_p95_s": r["budget"]["latency_p95_s"], "verdict": "pass" if verdict else "fail",
                "dataset_sha256": digest, "rows": len(rows), "pipeline_run": os.environ.get("RUN_URL") or "local"}
         for role, r in res.items()}, vchecks)
    table = ("| Metric | Baseline | Candidate | Floor | No regression | Result |\n|---|---|---|---|---|---|\n"
             + "\n".join(rows_out)
             + "\n\n**Fairness** (accuracy gap between groups; the selection-rate gap is reported)\n\n"
             "| Sensitive feature | Baseline gap | Candidate gap (accuracy per group) | Max gap | Not wider than baseline | Selection-rate gap | Result |\n"
             "|---|---|---|---|---|---|---|\n" + "\n".join(frows))
    budget = "| Measure | Baseline | Candidate | Check |\n|---|---|---|---|\n" + "\n".join(brows)
    record = {"schema": "model-evaluation-record/1", "kind": "classification", "purpose": "validation",
              "candidate": pack["candidate"], "baseline": pack["baseline"], "pack": pack["path"],
              "pack_version": pack["pack_version"], "dataset_sha": pack["dataset_sha"], "dataset_sha256": digest,
              "data": {"uri": d["uri"], "version": d["version"], "rows_scored": len(rows), "rows_total": total,
                       "target": d["target"], "positive": d["positive"]},
              "queries": len(rows), "judge": None, "judge_version": None, "margin": margin,
              "served": checks, "verdict": "pass" if verdict else "fail",
              "scores": {role: {"metrics": r["metrics"], "fairness": r["fairness"]} for role, r in res.items()},
              "budget": {role: r["budget"] for role, r in res.items()}, "budget_ok": budget_ok,
              "foundry": foundry, "tables": {"scores": table, "budget": budget},
              "requested_by": os.environ.get("GITHUB_ACTOR"), "commit": os.environ.get("GITHUB_SHA", "local"),
              "run": os.environ.get("RUN_URL"),
              "at": datetime.datetime.now(datetime.timezone.utc).isoformat(timespec="seconds")}
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(record, fh, indent=2)
    summary(f"### Platform evaluation (classification): `{pack['candidate']}` (candidate) vs `{baseline_label(pack)}` (baseline)\n\n"
            f"Hold-out `{d['uri']}` version {d['version']}: {len(rows)} rows scored, SHA-256 `{digest[:12]}` (approved) · "
            f"served versions checked: " + ", ".join(f"{r} {v['served']}" for r, v in checks.items())
            + f" · margin {margin:.0%}\n\n{table}\n\n**Latency** (single-row calls)\n\n{budget}\n\n"
            + foundry_lines(foundry)
            + f"**Verdict: {'PASS' if verdict else 'FAIL'}**" + ("" if verdict else ": the candidate stays onboarded; no validation is proposed."))
    if not verdict:
        sys.exit(f"Platform evaluation failed: {pack['candidate']} vs {baseline_label(pack)}")


# ---- Foundry: every evaluation in one place ------------------------------------------------------------------------

CHECKS_SCHEMA = {"type": "object", "required": ["check", "result", "expected"],
                 "properties": {k: {"type": "string"} for k in ("check", "baseline", "candidate", "limit", "result",
                                                                "expected")}}
CHECKS_GRADER = {"type": "string_check", "name": "check passed", "input": "{{item.result}}",
                 "reference": "{{item.expected}}", "operation": "eq"}


def check_row(check, baseline, candidate, limit, ok):
    """One row of the Foundry "verdict checks" run: a check of the verdict as the pipeline worked it out."""
    return {"check": check, "baseline": "—" if baseline is None else str(baseline), "candidate": str(candidate),
            "limit": str(limit), "result": "pass" if ok else "fail", "expected": "pass"}


def record_in_foundry(pack, items, schema, grader, metadata_by_role, checks=None):
    """Records a pipeline-scored evaluation (embedding, classic ML) in Foundry, in the platform-eval project of the
    candidate's hosting account, next to the chat models' evaluations:
      - one evaluation with a run per model (baseline, candidate) over its scored rows, graded per row by a string
        check: Foundry's own count cross-checks the pipeline's (e.g. correct rows = accuracy);
      - one evaluation "verdict checks" with a single run, a row per check of the verdict (floors, no regression,
        fairness limits, latency), so a reviewer reads the verdict in Foundry at a glance.
    Foundry can't call an Azure ML or Databricks endpoint, nor compute whole-dataset metrics (AUC, fairness gaps): the
    pipeline computes them. Foundry runs these slowly and sometimes fails one with no error: the IDs are kept as soon as
    a run is created, a failed run is created again once, and nothing waits more than a few minutes. A failure here is
    reported and doesn't change the verdict (the evidence record is the source of truth)."""
    try:
        from azure.ai.projects import AIProjectClient
        from azure.identity import AzureCliCredential
        endpoint = f"https://{account_of(pack['candidate'])}.services.ai.azure.com/api/projects/platform-eval"
        oai = AIProjectClient(endpoint=endpoint, credential=AzureCliCredential(process_timeout=60)).get_openai_client()
        title = f"{pack['kind']}: {pack['candidate']} vs {baseline_label(pack)} (pack v{pack['pack_version']})"
        meta = {"pipeline": "ai-gateway model evaluation", "kind": pack["kind"], "candidate": pack["candidate"],
                "baseline": str(pack.get("baseline") or "none"), "pack": pack["path"][:512],
                "dataset_sha256": pack["dataset_sha256"], "pipeline_run": os.environ.get("RUN_URL") or "local"}
        jobs = {}   # name -> {eval, run, rows, metadata}
        rows_eval = oai.evals.create(name=title, metadata=meta,
                                     data_source_config={"type": "custom", "item_schema": schema},
                                     testing_criteria=[grader])
        for role, rows in items.items():
            jobs[role] = {"eval": rows_eval.id, "rows": rows, "name": f"{role} {pack[role]}",
                          "metadata": {k: str(v)[:512] for k, v in list(metadata_by_role[role].items())[:16]}}
        if checks:
            checks_eval = oai.evals.create(name=f"verdict checks: {title}", metadata=meta,
                                           data_source_config={"type": "custom", "item_schema": CHECKS_SCHEMA},
                                           testing_criteria=[CHECKS_GRADER])
            jobs["checks"] = {"eval": checks_eval.id, "rows": checks, "name": "verdict checks",
                              "metadata": {"verdict": metadata_by_role["candidate"].get("verdict", ""),
                                           "pipeline_run": os.environ.get("RUN_URL") or "local"}}

        def start(job):
            run = oai.evals.runs.create(eval_id=job["eval"], name=job["name"], metadata=job["metadata"],
                                        data_source={"type": "jsonl", "source": {"type": "file_content",
                                                     "content": [{"item": r} for r in job["rows"]]}})
            job.update(run=run.id, status=run.status, url=getattr(run, "report_url", None))

        def poll(seconds):
            end = time.time() + seconds
            while time.time() < end and any(j["status"] not in ("completed", "failed", "canceled") for j in jobs.values()):
                time.sleep(15)
                for j in jobs.values():
                    if j["status"] not in ("completed", "failed", "canceled"):
                        r = oai.evals.runs.retrieve(run_id=j["run"], eval_id=j["eval"])
                        j.update(status=r.status, url=getattr(r, "report_url", None) or j["url"],
                                 counts=as_dict(getattr(r, "result_counts", None)))

        for j in jobs.values():
            start(j)
        poll(150)
        for name, j in jobs.items():
            if j["status"] in ("failed", "canceled"):   # Foundry sometimes fails one with no error: once more
                print(f"Foundry: {name} run {j['run']} {j['status']} ({as_dict(getattr(oai.evals.runs.retrieve(run_id=j['run'], eval_id=j['eval']), 'error', None)) or 'no error given'}); creating it again")
                j["failed_runs"] = j.get("failed_runs", []) + [j["run"]]
                start(j)
        if any(j.get("failed_runs") for j in jobs.values()):
            poll(120)
        out = {"project": endpoint, "runs": {}}
        for name, j in jobs.items():
            out["runs"][name] = {"eval_id": j["eval"], "run_id": j["run"], "status": j["status"], "url": j["url"],
                                 "counts": j.get("counts"), "failed_runs": j.get("failed_runs", [])}
            print(f"Foundry: {j['name']}: {j['status']} (evaluation {j['eval']}, run {j['run']}) {j['url'] or ''}")
        out["reports"] = {n: r["url"] for n, r in out["runs"].items()}
        return out
    except Exception as e:   # recording is an addition: the verdict and the evidence record stand without it
        print(f"::warning::Not recorded in Foundry: {type(e).__name__}: {str(e)[:300]}")
        return {"reports": {}, "runs": {}, "error": f"{type(e).__name__}: {str(e)[:300]}"}


def foundry_lines(foundry):
    """The "In Foundry" part of the summary and the evidence pull request: every run, linked when Foundry gives a link,
    else named by its IDs (still running in Foundry, or failed there)."""
    runs = foundry.get("runs") or {}
    if not runs:
        return f"**In Foundry:** not recorded ({foundry['error']})\n\n" if foundry.get("error") else ""
    parts = []
    for name, r in runs.items():
        label = f"[{name}]({r['url']})" if r.get("url") else f"{name} (`{r['eval_id']}` / `{r['run_id']}`)"
        parts.append(f"{label}: {r['status']}" + (" after one retry" if r.get("failed_runs") else ""))
    return (f"**In Foundry** (project `platform-eval` of `{foundry['project'].split('//')[1].split('.')[0]}`): "
            + " · ".join(parts) + "\n\n")


def change_log(pack):
    """What changes for consumers, against the model the candidate replaces: the definition fields that drive output and
    cost. Scores and budget are in their own tables."""
    cand = model_yaml(pack["candidate"])
    if pack["kind"] == "classification":
        def served(m):
            return (model_yaml(m).get("connected") or {}).get("served_model")
        if not pack["baseline"]:
            return f"A new model: nothing is replaced. Serves `{served(pack['candidate'])}` on its connected endpoint."
        return (f"| | {pack['baseline']} (replaced) | {pack['candidate']} (candidate) |\n|---|---|---|\n"
                f"| Served model | `{served(pack['baseline'])}` | `{served(pack['candidate'])}` |\n"
                f"| Endpoint | {(model_yaml(pack['baseline']).get('connected') or {}).get('endpoint')} | "
                f"{(cand.get('connected') or {}).get('endpoint')} |")
    if not pack["baseline"]:
        return ("A new capability: no model is replaced, so there is nothing to compare. Model "
                f"`{pack['candidate']}` {cand['model']['version']}, {cand['deployment']['sku']}, "
                f"{cand['deployment']['capacity']}k tokens per minute.")
    base = model_yaml(pack["baseline"])
    fields = [("Model", lambda m: m["model"]["name"]), ("Version", lambda m: m["model"]["version"]),
              ("Model type", lambda m: m.get("profile")), ("Deployment type", lambda m: m["deployment"]["sku"]),
              ("Capacity (k tokens per minute)", lambda m: m["deployment"]["capacity"]),
              ("Version upgrades", lambda m: m["deployment"].get("version_upgrade")),
              ("Guardrail", lambda m: m.get("guardrail"))]
    rows = []
    for label, get in fields:
        b, c = get(base), get(cand)
        rows.append(f"| {label} | {b} | {c} | {'same' if b == c else '**changed**'} |")
    role = "replaced" if pack.get("baseline_role", "replaced") == "replaced" else "reference model"
    return (f"| | {pack['baseline']} ({role}) | {pack['candidate']} (candidate) | |\n|---|---|---|---|\n"
            + "\n".join(rows))


def propose(path, record_file, blob):
    pack = load_pack(path)
    with open(record_file, encoding="utf-8") as fh:
        rec = json.load(fh)
    if rec.get("verdict") != "pass":
        sys.exit("Only a passed evaluation is proposed for validation.")
    gfile = os.path.join(model_folder(pack["candidate"]), "governance.yaml")
    with open(gfile, encoding="utf-8") as fh:
        text = fh.read()
    header = ""
    for line in text.splitlines(keepends=True):   # keep the file's leading comment
        if not line.startswith("#"):
            break
        header += line
    gov = yaml.safe_load(text) or {}
    old = (gov.get("lifecycle") or {}).get("state")
    # A reference-model baseline is a comparison only: nothing is replaced and there is no rollback target.
    compared = pack["baseline"]
    base = compared if pack.get("baseline_role", "replaced") == "replaced" else None
    evaluation_ref = {"verdict": "pass", "pack": f"{pack['path']} v{pack['pack_version']}"}
    if compared:
        evaluation_ref["baseline"] = compared
        evaluation_ref["baseline_role"] = "replaced" if base else "reference"
    if base:
        # the baseline's version evaluated against: a retirement notice for the baseline needs it to match the
        # version deployed then
        evaluation_ref["baseline_version"] = str(model_yaml(base)["model"]["version"])
    evaluation_ref.update({"dataset_sha256": rec.get("dataset_sha256", pack["dataset_sha256"]), "queries": rec["queries"],
                           "judge": pack["judge"], "judge_version": rec.get("judge_version"),
                           "run": rec.get("run"), "record": blob, "at": rec["at"]})
    lifecycle = {"state": "validated"}
    if base:
        lifecycle["replaces"] = base
    lifecycle["evaluation"] = evaluation_ref
    # Rollback: projects that move to the candidate can go back to the model it replaces, which stays available to
    # them until it is retired. A new capability has no rollback target: a project removes it instead.
    lifecycle["rollback_target"] = base
    # Monitoring plan: the approved result is the baseline later re-evaluations of this model are compared with.
    lifecycle["monitoring"] = {"baseline_record": blob, "pack": f"{pack['path']} v{pack['pack_version']}",
                               "recheck": "scheduled re-evaluation with the same pack, compared with baseline_record; "
                                          "a drop beyond the pack's margin opens an issue"}
    gov["lifecycle"] = lifecycle
    with open(gfile, "w", encoding="utf-8") as fh:
        fh.write(header + yaml.safe_dump(gov, sort_keys=False))
    gov_doc = governance(pack["candidate"])
    # Classic ML records each Foundry run in detail (a dict per run); chat and embedding records keep only the run IDs
    # and the report links.
    detailed = any(isinstance(r, dict) for r in (rec["foundry"].get("runs") or {}).values())
    reports = (foundry_lines(rec["foundry"]).strip() if detailed else
               " · ".join(f"[{r} report in Foundry]({u})" for r, u in (rec["foundry"].get("reports") or {}).items() if u))
    if base:
        intro = (f"The platform evaluation of **{pack['candidate']}** passed against **{base}**, the model it would "
                 f"replace.\nApproving this pull request validates **{pack['candidate']}** for use: its lifecycle moves "
                 f"from **{old}** to\n**validated**, and every project that uses {base} is told it can evaluate "
                 f"{pack['candidate']} for its own\nagents. Nothing switches automatically: each project evaluates and "
                 "approves its own agents.")
        rule = "every evaluator must meet its floor and not regress beyond the margin"
        rollback = (f"`{base}`: it stays available to every project that allows it until it is retired, so a project "
                    f"that moves to {pack['candidate']} can switch its agents back.")
    elif compared:
        intro = (f"The platform evaluation of **{pack['candidate']}** passed against **{compared}**, the reference model "
                 f"of its type. It is a **new capability**: it replaces no model, so nothing switches and no project is "
                 f"told automatically. Approving this pull request moves its lifecycle from **{old}** to **validated**; a "
                 "project that wants it adds it to its own project.yaml and evaluates its agents.")
        rule = "every evaluator must meet its floor and not regress beyond the margin against the reference model"
        rollback = "none: nothing is replaced. A project that adopts it rolls back by removing it from its project.yaml."
    else:
        intro = (f"The platform evaluation of **{pack['candidate']}** passed. It is the **first model of its type**: "
                 f"there is no model\nto compare with, so it was judged on fixed floors, hard stops and a fixed budget. Approving "
                 f"this pull request moves its\nlifecycle from **{old}** to **validated**. No project is told "
                 "automatically: a project that wants it adds it to\nits own project.yaml and evaluates its agents.")
        rule = "every evaluator must meet its floor; hard stops must pass every item"
        rollback = "none: nothing is replaced. A project that adopts it rolls back by removing it from its project.yaml."
    print(f"""## What you are validating

{intro}

| | |
|---|---|
| Risk tier | {gov_doc.get('tier')} (AICOE record {gov_doc.get('tier_record')}) |
| AI Impact Assessment | {gov_doc.get('aiia')} |
| Affects people | {'**Yes**' if gov_doc.get('affects_people') else 'No'} |
| Evaluation | {rec['queries']} {'hold-out rows' if pack['kind'] == 'classification' else 'queries'}, pack `{pack['path']}` v{pack['pack_version']} ({rec.get('selection') or ('embedding checks' if pack['kind'] == 'embedding' else 'pack evaluators')}), {('judge `' + str(pack['judge']) + '` version ' + str(rec.get('judge_version'))) if pack['judge'] else 'no judge (computed checks)'}, margin {rec['margin']:.0%} |
| Dataset (frozen) | SHA-256 `{rec.get('dataset_sha256', pack['dataset_sha256'])}` |
| Run | {rec.get('run')} · {reports} |
| Evidence (immutable) | `{blob}` in the records store |
| Started by | @{rec.get('requested_by')} (can't approve this: check separation-of-duties) |

**Scores** ({'metrics on the hold-out data, computed by the pipeline' if pack['kind'] == 'classification' else 'pass rates with 95% confidence intervals'}; {rule})

{rec['tables']['scores']}

**Budget** ({'measured by the pipeline, one call per text' if pack['kind'] == 'embedding' else 'single-row calls to each endpoint' if pack['kind'] == 'classification' else 'from the Foundry evaluation run'})

{rec['tables']['budget']}

**What changes** (against the model it replaces)

{change_log(pack)}

**Rollback target:** {rollback}

**Monitoring plan:** this evaluation (`{blob}`) becomes the approved baseline for {pack['candidate']}. Later
re-evaluations use the same pack and are compared with it; a drop beyond the margin opens an issue and sends the
model back through evaluation. Recorded in `lifecycle.monitoring`.

**Read this before approving:** {('the metrics come from ' + str(rec['queries']) + ' hold-out rows owned by the data team; check that they represent the population the model will be used on, and that the fairness groups are the ones that matter for this use case.') if pack['kind'] == 'classification' else (str(rec['queries']) + ' queries prove the pipeline works, not the model' + "'" + 's quality. With 15 queries one answer moves a pass rate by about 7 points. A validation pack needs a few hundred queries per use-case family, agreed with model risk.')}

## How to decide

- **Validate:** *Files changed* → *Review changes* → **Approve**.
- **Validate with conditions:** add them to `lifecycle.conditions` in `governance.yaml` as a suggestion in your
  review, then approve once they're in.
- **Send back or reject:** **Request changes** with your findings, or close this pull request with the reason.
""")


if __name__ == "__main__":
    cmds = {"run": lambda a: run(a[0], a[1]), "propose": lambda a: propose(a[0], a[1], a[2]),
            "calibrate": lambda a: calibrate(a[0], a[1], a[2], a[3] if len(a) > 3 else None)}
    if len(sys.argv) < 2 or sys.argv[1] not in cmds:
        sys.exit(__doc__)
    cmds[sys.argv[1]](sys.argv[2:])
