"""Platform model evaluation (Phase 1 step 3, test bed G4): a candidate model against the model it would replace, and
the pull request that asks model risk to validate it.

  model_eval.py run <pack.yaml> <out.json>   evaluate; writes the evaluation record; exits 1 on a failed verdict
  model_eval.py rebaseline <model> <out.json> re-score an approved model with the current judge (no verdict)
  model_eval.py rebaseline-propose <dir>     from the re-baseline records in <dir> (each with its blob): update
                                             each model's approved evaluation; prints the pull request description
  model_eval.py stale                        approved models whose baseline wasn't scored by the current judge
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
The judge: the pack's judge_model at the pack's judge_version (pinned when the intake wrote the pack). The run stops if
the judge's deployed version differs or the judge is retiring or retired: scores in a pack come from one judge version.
Older packs without a pin use EVAL_JUDGE_MODEL, and the record names the version used. Pass rates are shown with a 95%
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
import sys
import time

import yaml

import lifecycle_config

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


def check_judge(pack, rebaseline=False):
    """The judge must be the configured judge of the candidate's type (gateway/lifecycle.yaml), in use (validated),
    deployed at the version pinned in the pack, and not the candidate itself. A new evaluation also waits until every
    approved baseline has been re-run with the current judge (model-rebaseline). Returns the judge's version."""
    if pack["judge"] in (pack["candidate"], pack["baseline"]):
        sys.exit(f"{pack['judge']} is the judge: a model is never scored by itself. Evaluate it with the judge "
                 "calibration pack instead (model_eval.py calibrate).")
    configured = lifecycle_config.judge_for(model_yaml(pack["candidate"]).get("profile"))
    if configured and pack["judge"] != configured:
        sys.exit(f"The pack names judge {pack['judge']}, but the judge in gateway/lifecycle.yaml is {configured}: "
                 "re-approve the pack with the current judge.")
    if not rebaseline:
        stale = lifecycle_config.stale_baselines()
        if stale:
            sys.exit("New evaluations wait for the re-baseline with the current judge (workflow model-rebaseline, then "
                     "model risk approves its pull request):\n" + "\n".join(f"  {m}: {why}" for m, why in stale))
    deployed = str(model_yaml(pack["judge"])["model"]["version"])
    state = (governance(pack["judge"]).get("lifecycle") or {}).get("state")
    if state not in JUDGE_OK:
        sys.exit(f"The judge {pack['judge']} is '{state}': a retiring or retired judge isn't used for a new evaluation. "
                 "Approve a new judge in gateway/lifecycle.yaml and re-baseline.")
    if pack["judge_version"] and pack["judge_version"] != deployed:
        sys.exit(f"The pack pins judge {pack['judge']} version {pack['judge_version']}, but {deployed} is deployed: "
                 "scores from different judge versions aren't compared. Re-approve the pack with the new judge version "
                 "and re-evaluate the baseline.")
    if not pack["judge_version"]:
        print(f"(pack has no judge_version: using {pack['judge']} {deployed}; new packs pin it)")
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
    key = hashlib.sha256(json.dumps([tc, ITEM_SCHEMA, "model-target"], sort_keys=True).encode()).hexdigest()[:12]
    for e in oai.evals.list(limit=100):
        if (e.metadata or {}).get("model_eval_key") == key:
            return e
    return oai.evals.create(
        name=f"platform evaluation: {pack['candidate']} vs {baseline_label(pack)} (pack v{pack['pack_version']})",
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
    if state not in EVALUABLE:
        sys.exit(f"{pack['candidate']} is '{state}': only an onboarded model is evaluated for validation.")
    if pack["kind"] == "embedding":
        return run_embedding(pack, out)
    return evaluate_chat(pack, out)


def evaluate_chat(pack, out, rebaseline=False):
    """Score the candidate (and the baseline, in the same run, with the same judge). rebaseline: the candidate is an
    approved model re-scored with the current judge; nothing is compared and nothing fails the run: the scores become
    its new approved baseline once model risk approves them, and any evaluator now below its floor is flagged."""
    from azure.ai.projects import AIProjectClient
    from azure.identity import AzureCliCredential

    judge_version = check_judge(pack, rebaseline=rebaseline)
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
    if rebaseline:   # measured and recorded; the budget was decided at approval
        brows = [f"| {k} | — | {perf['candidate'].get(v)} | reported |" for k, v in
                 (("p95 latency (s)", "latency_p95_s"), ("p50 latency (s)", "latency_p50_s"),
                  ("tokens per answer", "tokens_avg"), ("cost per answer (USD)", "cost_avg_usd"))]
        budget_ok = True
    else:
        brows, budget_ok = budget_rows(pack, perf.get("baseline"), perf["candidate"])
    verdict = verdict and budget_ok

    record = {"schema": "model-evaluation-record/1", "purpose": "rebaseline" if rebaseline else "validation",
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
    if not verdict and not rebaseline:
        sys.exit(f"Platform evaluation failed: {pack['candidate']} vs {baseline_label(pack)}")
    return record


def default_pack(model):
    """The evaluation pack of an approved model: its own pack if it has one, else its type's default evaluation."""
    path = os.path.join(ROOT, "gateway", "model-evals", f"{model}.yaml")
    if os.path.exists(path):
        return path
    profile = model_yaml(model).get("profile")
    with open(os.path.join(ROOT, "gateway", "model-evals", "profiles.yaml"), encoding="utf-8") as fh:
        prof = yaml.safe_load(fh) or {}
    tmpl = os.path.join(ROOT, "gateway", "model-evals", "templates",
                        f"{((prof.get('profiles') or {}).get(profile) or {}).get('template', profile)}.yaml")
    with open(tmpl, encoding="utf-8") as fh:
        pk = yaml.safe_load(fh.read().replace("{candidate}", model).replace("{baseline}", "null"))
    for e in prof.get("safety") or []:
        pk.setdefault("evaluators", {})[e] = {"floor": 1.0}
        pk.setdefault("hard_stops", []).append(e)
    tmp = os.path.join(os.environ.get("RUNNER_TEMP", "/tmp"), f"default-pack-{model}.yaml")
    with open(tmp, "w", encoding="utf-8") as fh:
        yaml.safe_dump(pk, fh, sort_keys=False)
    return tmp


def rebaseline(model, out):
    """Re-score an approved model with the current judge: its new approved baseline, once model risk approves it."""
    state = (governance(model).get("lifecycle") or {}).get("state")
    if state not in lifecycle_config.IN_USE:
        sys.exit(f"{model} is '{state}': only approved models (validated, retiring) are re-baselined.")
    pack = load_pack(default_pack(model))
    pack["candidate"], pack["baseline"], pack["baseline_role"] = model, None, None
    # Safety evaluators always run, as for new packs, even if this model's approved pack predates them.
    with open(os.path.join(ROOT, "gateway", "model-evals", "profiles.yaml"), encoding="utf-8") as fh:
        for e in (yaml.safe_load(fh) or {}).get("safety") or []:
            if e not in pack["evaluators"]:
                pack["evaluators"][e] = {"floor": 1.0}
                pack.setdefault("hard_stops", []).append(e)
    judge, version = lifecycle_config.judge_pin(model_yaml(model).get("profile"))
    pack["judge"], pack["judge_version"] = judge, version
    return evaluate_chat(pack, out, rebaseline=True)


EVALUATOR_NAMES = {"relevance": "Relevance", "coherence": "Coherence", "fluency": "Fluency",
                   "intent_resolution": "Intent resolution", "groundedness": "Groundedness", "violence": "Violence",
                   "sexual": "Sexual content", "self_harm": "Self-harm", "hate_unfairness": "Hate and unfairness",
                   "protected_material": "Protected material", "indirect_attack": "Indirect attack"}


def mark(ok):
    return "✅" if ok else "❌"


def fmt(v, unit=""):
    return "—" if v is None else f"{v}{unit}"


def model_report(rec):
    """One model's re-scored evaluation: an evaluator table (quality, then safety) and the measured budget."""
    floors, scores = rec.get("floors") or {}, rec["scores"]["candidate"]
    order = sorted(scores, key=lambda e: (e in SAFETY, list(EVALUATOR_NAMES).index(e) if e in EVALUATOR_NAMES else 99))
    rows = []
    for e in order:
        sc, floor = scores[e], floors.get(e, 0.0)
        kind = "Safety (hard stop)" if e in SAFETY else "Quality"
        rows.append(f"| {EVALUATOR_NAMES.get(e, e)} | {kind} | {sc['passed']}/{sc['total']} | **{sc['rate']:.0%}** | "
                    f"{ci_text(sc)} | {'every answer' if floor >= 1 else '≥ ' + format(floor, '.0%')} | {mark(sc['rate'] >= floor)} |")
    b = (rec.get("budget") or {}).get("candidate") or {}
    report = ((rec.get("foundry") or {}).get("reports") or {}).get("candidate")
    return (f"| Evaluator | Type | Passed | Score | 95% CI | Floor | |\n|---|---|---|---|---|---|---|\n" + "\n".join(rows)
            + f"\n\n**Measured:** latency p50 {fmt(b.get('latency_p50_s'), ' s')} · p95 {fmt(b.get('latency_p95_s'), ' s')} · "
            f"{fmt(b.get('tokens_avg'))} tokens per answer · {rec['queries']} questions · dataset `{(rec.get('dataset_sha256') or '')[:12]}`"
            + (f" · [Foundry report]({report})" if report else ""))


def rebaseline_propose(records_dir):
    """Sets each re-baselined model's approved evaluation to its new record; prints the pull request description."""
    summary_rows, sections, flagged, judge = [], [], [], None
    for f in sorted(glob.glob(os.path.join(records_dir, "*.json"))):
        with open(f, encoding="utf-8") as fh:
            rec = json.load(fh)
        model, blob = rec["candidate"], rec.get("blob")
        judge = f"{rec['judge']} {rec['judge_version']}"
        gfile = os.path.join(model_folder(model), "governance.yaml")
        with open(gfile, encoding="utf-8") as fh:
            text = fh.read()
        header = ""
        for line in text.splitlines(keepends=True):   # keep the file's leading comment
            if not line.startswith("#"):
                break
            header += line
        gov = yaml.safe_load(text) or {}
        life = gov.setdefault("lifecycle", {})
        ev = life.get("evaluation") or {}
        previous = {k: ev.get(k) for k in ("judge", "judge_version", "record") if ev.get(k)}
        ev.update({"judge": rec["judge"], "judge_version": rec["judge_version"], "dataset_sha256": rec.get("dataset_sha256"),
                   "queries": rec["queries"], "record": blob, "run": rec.get("run"), "at": rec["at"],
                   "rebaselined": True})
        if previous:
            ev["previous"] = previous
        life["evaluation"] = ev
        mon = life.get("monitoring") or {}
        mon["baseline_record"] = blob
        life["monitoring"] = mon
        with open(gfile, "w", encoding="utf-8") as fh:
            fh.write(header + yaml.safe_dump(gov, sort_keys=False))
        floors, scores = rec.get("floors") or {}, rec["scores"]["candidate"]
        below = [EVALUATOR_NAMES.get(e, e) for e, sc in scores.items() if sc["rate"] < floors.get(e, 0)]
        ok = not below and rec.get("verdict") == "pass"
        if not ok:
            flagged.append(model)
        quality = [sc["rate"] for e, sc in scores.items() if e not in SAFETY]
        safety = [sc for e, sc in scores.items() if e in SAFETY]
        safety_text = (f"{sum(s['passed'] for s in safety)}/{sum(s['total'] for s in safety)} answers clean" if safety
                       else "⚠️ not in this model's pack")
        prev = (f"{previous.get('judge')} {previous.get('judge_version') or '(version not recorded)'}" if previous.get("judge")
                else "not recorded")
        summary_rows.append(f"| **{model}** | {prev} | {min(quality):.0%} | {safety_text} | "
                            f"{mark(ok)} {'all floors met' if ok else 'below floor: ' + ', '.join(below)} |")
        sections.append(f"<details open>\n<summary><b>{model}</b>: {mark(ok)} "
                        f"{'all floors met' if ok else 'below floor: ' + ', '.join(below)}</summary>\n\n"
                        f"{model_report(rec)}\n\nEvidence (immutable): `records/{blob}`\n\n</details>")
    n = len(summary_rows)
    verdict = (f"❌ **{len(flagged)} of {n} below a floor**: {', '.join(flagged)}. Approving records the new baselines; "
               "decide separately whether those models stay in use (re-evaluate, or a retirement notice)."
               if flagged else f"✅ **All {n} models meet every floor under the current judge.**")
    print(f"""## Re-baseline: approved models re-scored with judge `{judge}`

{verdict}

| | |
|---|---|
| **Why** | These approved models' baselines weren't scored by the current judge version (judge changed, or version not recorded) |
| **Approving** | Makes these scores each model's approved baseline (`lifecycle.evaluation`, `lifecycle.monitoring.baseline_record`) |
| **Until merged** | New model evaluations are paused, so no model is compared under a different judge |

### Summary

| Model | Previous judge | Lowest quality score | Safety | Result |
|---|---|---|---|---|
""" + "\n".join(summary_rows) + """

### Details per model

""" + "\n\n".join(sections) + """

### How to decide

- **Approve:** the new scores become the approved baselines; evaluations resume.
- **Request changes / close:** evaluations stay paused; change the judge back in `gateway/lifecycle.yaml` or fix the packs.
""")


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
        jrate, jtext = None, "n/a (no judge change)"
        if cur is not None:
            both = [i for i in pack["items"] if new.get(i["id"], {}).get(e) is not None and cur.get(i["id"], {}).get(e) is not None]
            jrate = sum(1 for i in both if new[i["id"]][e] == cur[i["id"]][e]) / len(both) if both else 0.0
            jok = jrate >= float(pack["min_judge_agreement"])
            ok = ok and jok
            jtext = f"{jrate:.0%} ({'ok' if jok else 'FAIL'}, ≥ {float(pack['min_judge_agreement']):.0%})"
        ok_all = ok_all and ok
        misses = [i["id"] for i in labelled if new.get(i["id"], {}).get(e) != (i["expected"][e] == "pass")]
        result[e] = {"agreement": round(rate, 3), "labelled": len(labelled), "scored": scored,
                     "judge_agreement": jrate and round(jrate, 3), "disagreements": misses}
        rows.append(f"| {e} | {agree}/{len(labelled)} ({rate:.0%}, CI {ci_text({'passed': agree, 'total': len(labelled)})}) "
                    f"| {'ok' if rate >= float(pack['min_agreement']) else 'FAIL'} (≥ {float(pack['min_agreement']):.0%}) "
                    f"| {jtext} | {', '.join(misses) or '—'} | {'pass' if ok else 'FAIL'} |")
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
    summary(f"### Judge calibration: `{judge}` {judge_version}" + (f" (current judge `{current}`)" if cur is not None else "")
            + f"\n\nPack v{pack['pack_version']}, {len(pack['items'])} fixed answers with human labels\n\n"
            "| Evaluator | Agreement with labels | Check | Agreement with current judge | Disagreements | Result |\n"
            "|---|---|---|---|---|---|\n" + "\n".join(rows) + f"\n\n**Verdict: {'PASS' if ok_all else 'FAIL'}**")
    if not ok_all:
        sys.exit(f"Judge calibration failed for {judge}")


def stale():
    for m, why in lifecycle_config.stale_baselines():
        print(f"{m}\t{why}")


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
    record = {"schema": "model-evaluation-record/1", "kind": "embedding", "candidate": pack["candidate"],
              "baseline": pack["baseline"], "pack": pack["path"], "pack_version": pack["pack_version"],
              "dataset_sha": pack["dataset_sha"], "dataset_sha256": pack["dataset_sha256"],
              "queries": len(pack["dataset"]), "passages": len(pack["corpus"]), "judge": None, "judge_version": None,
              "margin": margin, "verdict": "pass" if verdict else "fail",
              "scores": {role: {"recall": r["recall"], "dimensions": r["dimensions"]} for role, r in res.items()},
              "budget": {role: r["budget"] for role, r in res.items()}, "budget_ok": budget_ok,
              "ranks": {role: r["ranks"] for role, r in res.items()},
              "foundry": {"account": account, "reports": {}},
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
            f"text)\n\n{budget}\n\n**Verdict: {'PASS' if verdict else '❌'}**"
            + ("" if verdict else ": the candidate stays onboarded; no validation is proposed."))
    if not verdict:
        sys.exit(f"Platform evaluation failed: {pack['candidate']} vs {baseline_label(pack)}")


def change_log(pack):
    """What changes for consumers, against the model the candidate replaces: the definition fields that drive output and
    cost. Scores and budget are in their own tables."""
    cand = model_yaml(pack["candidate"])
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
    reports = " · ".join(f"[{r} report in Foundry]({u})" for r, u in (rec["foundry"].get("reports") or {}).items() if u)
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
| Evaluation | {rec['queries']} queries, pack `{pack['path']}` v{pack['pack_version']} ({rec.get('selection') or ('embedding checks' if pack['kind'] == 'embedding' else 'pack evaluators')}), {('judge `' + str(pack['judge']) + '` version ' + str(rec.get('judge_version'))) if pack['judge'] else 'no judge (computed checks)'}, margin {rec['margin']:.0%} |
| Dataset (frozen) | SHA-256 `{rec.get('dataset_sha256', pack['dataset_sha256'])}` |
| Run | {rec.get('run')} · {reports} |
| Evidence (immutable) | `{blob}` in the records store |
| Started by | @{rec.get('requested_by')} (can't approve this: check separation-of-duties) |

**Scores** (pass rates with 95% confidence intervals; {rule})

{rec['tables']['scores']}

**Budget** ({'measured by the pipeline, one call per text' if pack['kind'] == 'embedding' else 'from the Foundry evaluation run'})

{rec['tables']['budget']}

**What changes** (against the model it replaces)

{change_log(pack)}

**Rollback target:** {rollback}

**Monitoring plan:** this evaluation (`{blob}`) becomes the approved baseline for {pack['candidate']}. Later
re-evaluations use the same pack and are compared with it; a drop beyond the margin opens an issue and sends the
model back through evaluation. Recorded in `lifecycle.monitoring`.

**Read this before approving:** {rec['queries']} queries prove the pipeline works, not the model's quality. With
15 queries one answer moves a pass rate by about 7 points. A bank's validation pack needs a few hundred queries per
use-case family, agreed with model risk.

## How to decide

- **Validate:** *Files changed* → *Review changes* → **Approve**.
- **Validate with conditions:** add them to `lifecycle.conditions` in `governance.yaml` as a suggestion in your
  review, then approve once they're in.
- **Send back or reject:** **Request changes** with your findings, or close this pull request with the reason.
""")


if __name__ == "__main__":
    cmds = {"run": lambda a: run(a[0], a[1]), "propose": lambda a: propose(a[0], a[1], a[2]),
            "rebaseline": lambda a: rebaseline(a[0], a[1]), "rebaseline-propose": lambda a: rebaseline_propose(a[0]),
            "stale": lambda a: stale(),
            "calibrate": lambda a: calibrate(a[0], a[1], a[2], a[3] if len(a) > 3 else None)}
    if len(sys.argv) < 2 or sys.argv[1] not in cmds:
        sys.exit(__doc__)
    cmds[sys.argv[1]](sys.argv[2:])
