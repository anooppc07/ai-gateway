"""Model onboarding intake (Phase 1, step 1): checks a "Model onboarding request" issue and writes the model folder of
the pull request that the approvers review. The pull request review is the approval of record.

  intake.py check                 reads ISSUE_BODY; prints a JSON result {complete, refused, errors, labels, fields}
  intake.py render <out_dir>      reads ISSUE_BODY, ISSUE_NUMBER, REQUESTER; writes model.yaml and docs.md, tests.yaml
                                  (AI platform owns them) and governance.yaml (model risk owns it) into
                                  <out_dir>/<hosting account>/models/<model>/ and prints that folder
  intake.py pack <out_file>       reads ISSUE_BODY, ISSUE_NUMBER; writes the evaluation pack: the template of the model
                                  type (gateway/model-evals/profiles.yaml), the evaluators chosen or the type's default,
                                  the safety evaluators, the baseline and the pinned judge version
  intake.py summary               reads ISSUE_BODY, ISSUE_NUMBER, REQUESTER; prints the pull request description: a
                                  plain-language summary for approvers who don't read YAML

The issue forms are .github/ISSUE_TEMPLATE/model-onboarding-{chat,embedding,connected,trained}.yml, with the same
labels. GitHub renders each field as "### <label>" followed by the value ("_No response_" when empty).
"""
import datetime
import glob
import json
import os
import re
import sys

import yaml

import lifecycle_config

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ACCOUNTS = os.path.join(ROOT, "gateway", "foundry-accounts")
LABELS = {  # issue form label -> field
    "Model name": "model_name", "Model version": "model_version", "Provider": "provider", "Model type": "profile",
    "Capacity requested (thousand tokens per minute)": "capacity", "Model owner": "owner", "Model sponsor": "sponsor",
    "Business use case": "use_case", "Intended use and limitations": "intended_use", "Risk tier": "tier",
    "AICOE tier record ID": "tier_record", "AI Impact Assessment (AIIA) reference": "aiia",
    "Does the use case affect people (decisions about individuals)?": "affects_people",
    "New capability or replacement": "relation",
    "Replaces model (optional)": "replaces",
    "Requesting project(s)": "projects",
    "Evaluation": "evaluation",
    'Evaluators (chat models, with "Choose evaluators" only)': "evaluators",
    "Provider retirement date of this version (connected endpoints only)": "provider_retirement",
    "Embedding dimensions (embedding models only)": "embedding_dimensions",
    "Model source": "source",
    "Hosting (connected and trained models)": "hosting",
    "Endpoint base URL (connected endpoints only)": "endpoint_url",
    "Provider model ID (connected endpoints only)": "provider_model",
    "Authentication to the endpoint (connected endpoints only)": "endpoint_auth",
    "Key Vault secret holding the key (connected endpoints with an API key only)": "key_secret",
    "Where prompts and answers are processed (connected endpoints only)": "data_location",
    "Data-processing agreement or vendor assessment (connected endpoints only)": "dpa_reference",
    "Deployment name in the hosting account (trained models only)": "deployment_name",
    "Base model and version (trained models only)": "base_model",
    "Training lineage reference (trained models only)": "lineage",
    "Originating evaluation record (trained models only)": "evaluation_record",
    "Model card (trained models only)": "model_card",
    "Evaluation dataset reference (trained models only)": "dataset_uri",
    "Evaluation dataset version (trained models only)": "dataset_version",
    "Evaluation dataset SHA-256 (trained models only)": "dataset_sha256",
    "Endpoint resource ID (classic ML models only)": "aml_endpoint",
    "Target column and positive class (classic ML models only)": "target_column",
    "Sensitive features to check fairness on (classic ML models only)": "sensitive_features",
}
# Required only in some cases, checked in check(): embedding_dimensions for embedding models; hosting, the connected
# endpoint and the training evidence by source. "source" is optional for requests opened before the field existed
# (they are catalog models).
CONNECTED_FIELDS = ["endpoint_url", "provider_model", "endpoint_auth", "data_location", "dpa_reference"]
TRAINED_FIELDS = ["base_model", "lineage", "evaluation_record", "model_card", "dataset_uri", "dataset_version",
                  "dataset_sha256"]
# A classic ML model (model type classification): trained by a team, served on its own Azure ML or Databricks endpoint
# (connected), evaluated on the data owner's hold-out data shared read-only. No base model; no provider retirement date.
CLASSIC_FIELDS = ["aml_endpoint", "target_column", "sensitive_features"]
CLASSIC_PROFILES = {"classification"}
# "relation" and "projects" came with onboarding v2: required when the request's form has them, absent on older
# requests (checked in check()).
V2_FIELDS = ("relation", "projects")
NEW_CAPABILITY, REPLACEMENT = ("New capability (doesn't replace a model in use)", "Replaces a model in use (name it below)")
PROJECT_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
OPTIONAL = ({"replaces", "relation", "projects", "embedding_dimensions", "source", "hosting", "key_secret", "deployment_name", "evaluation",
             "evaluators", "provider_retirement"}
            | set(CONNECTED_FIELDS) | set(TRAINED_FIELDS) | set(CLASSIC_FIELDS))
CATALOG, CONNECTED, TRAINED = ("Platform-provided (Foundry catalog)", "Third-party provider (connected)",
                               "Trained or fine-tuned by a team")
FINE_TUNED = "Fine-tuned Azure OpenAI model, deployed in the hosting account"
CONNECTED_HOSTING = {   # hosting option -> connected provider recorded in model.yaml
    "Connected endpoint: Azure Databricks Model Serving": "databricks",
    "Connected endpoint: Google Gemini API or Vertex AI": "gemini",
    "Connected endpoint: other OpenAI-compatible endpoint": "openai-compatible",
    "Connected endpoint: Azure Machine Learning online endpoint": "azureml",
}
ENTRA_PROVIDERS = {"databricks", "azureml"}   # providers the gateway reaches with its managed identity (Entra)
AML_ENDPOINT_RE = re.compile(r"^/subscriptions/[0-9a-f-]{36}/resourceGroups/[^/]+/providers/Microsoft\.MachineLearningServices/"
                             r"workspaces/[^/]+/onlineEndpoints/[^/]+$", re.I)
AML_MODEL_RE = re.compile(r"^azureml:([a-zA-Z0-9][a-zA-Z0-9_.-]*):(\d+)$")
HOSTING_REFUSED = {
    "Bring Your Own Weights in Foundry (preview)":
        "Bring Your Own Weights in Foundry is the target pattern for trained models but is in preview and not enabled "
        "on this platform yet; host the model on a connected endpoint meanwhile.",
}
MANAGED_IDENTITY = "Managed identity (Microsoft Entra; Azure Databricks, Azure Machine Learning)"
KEY_VAULT = "API key held in Key Vault"
KV_SECRET_RE = re.compile(r"^https://[a-z0-9-]{3,24}\.vault\.azure\.net/secrets/[A-Za-z0-9-]{1,127}(/[0-9a-f]{32})?/?$")
SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
PLACEHOLDERS = {"_No response_", "_no response_"}
PROFILES_FILE = os.path.join(ROOT, "gateway", "model-evals", "profiles.yaml")
CHOOSE = "Choose evaluators (below)"
SAFETY_CHOOSABLE = ("protected_material", "indirect_attack")   # chosen on the form; every answer must pass them
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TEMPLATES = os.path.join(ROOT, "gateway", "model-evals", "templates")
PROFILES = {"general-purpose": "openai", "reasoning": "openai", "embedding": "embeddings",
            "classification": "score"}   # profile -> gateway api
NAME_RE = re.compile(r"^[a-z0-9][a-z0-9.-]{0,62}$")
VERSION_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}|\d+(\.\d+)*)$")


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
    out = {}
    for k, v in fields.items():
        # GitHub's placeholder for an empty field stays in the body when someone later types a value above or below
        # it, so drop it wherever it appears, not only when it's the whole value.
        v = "\n".join(line for line in v.splitlines() if line.strip() not in PLACEHOLDERS).strip()
        out[k] = "" if v in ("", "None") else v
    if not out.get("provider"):
        out["provider"] = derived_provider(out)
    return out


# The forms don't ask for the provider: it follows from the form (a Foundry catalog model is sold by Azure) and, for
# connected and trained models, from the hosting chosen. Requests made with the old single form still give it.
FOUNDRY_PROVIDER = "Azure OpenAI (Foundry Models sold by Azure)"
HOSTING_PROVIDER = {
    "Fine-tuned Azure OpenAI model, deployed in the hosting account": FOUNDRY_PROVIDER,
    "Connected endpoint: Azure Databricks Model Serving": "Azure Databricks",
    "Connected endpoint: Google Gemini API or Vertex AI": "Google",
    "Connected endpoint: other OpenAI-compatible endpoint": "Other provider (OpenAI-compatible endpoint)",
    "Connected endpoint: Azure Machine Learning online endpoint": "Azure Machine Learning (a team's own model)",
}


def derived_provider(fields):
    hosting = fields.get("hosting", "")
    if hosting:
        return HOSTING_PROVIDER.get(hosting, "")
    return FOUNDRY_PROVIDER if (fields.get("source") or "Platform-provided (Foundry catalog)").startswith("Platform") else ""


def label_of(key):
    return next(lbl for lbl, k in LABELS.items() if k == key)


def eval_profiles():
    with open(PROFILES_FILE, encoding="utf-8") as fh:
        return yaml.safe_load(fh) or {}


def chosen_evaluators(fields):
    """The evaluators ticked on the form ("- [X] Relevance (...)"), as Foundry built-in names; unknown ticks are
    returned under None so check() can name them."""
    choosable = eval_profiles().get("choosable") or {}
    out = []
    for line in (fields.get("evaluators") or "").splitlines():
        m = re.match(r"^\s*-\s*\[[xX]\]\s*(.+?)\s*(\(.*\))?\s*$", line)
        if m:
            out.append(choosable.get(m.group(1).strip()))
    return out


def lifecycle_state(name):
    found = glob.glob(os.path.join(ACCOUNTS, "*", "models", name, "governance.yaml"))
    if not found:
        return None
    with open(found[0], encoding="utf-8") as fh:
        return ((yaml.safe_load(fh) or {}).get("lifecycle") or {}).get("state")


def live_version_of(fields):
    """Another version of a catalog model already on the platform: the gateway name of the version in use (its folder
    is the model name) and that version, else (None, None)."""
    name = fields.get("model_name", "").lower()
    if not name or (fields.get("source") or CATALOG) != CATALOG:
        return None, None
    found = glob.glob(os.path.join(ACCOUNTS, "*", "models", name, "model.yaml"))
    if len(found) != 1:
        return None, None
    with open(found[0], encoding="utf-8") as fh:
        m = (yaml.safe_load(fh) or {}).get("model") or {}
    live, asked = str(m.get("version", "")), fields.get("model_version", "")
    if asked and live and asked != live and str(m.get("name", "")).lower() == name:
        return name, live
    return None, None


def gateway_name(fields):
    """The gateway name: the model name; for another version of a model already on the platform, <model>-<version>,
    so both versions can be on the platform at once (the new one is evaluated against the one in use)."""
    name = fields.get("model_name", "").lower()
    current, _ = live_version_of(fields)
    return f"{name}-{fields['model_version'].lower()}" if current else name


def baseline_of(fields):
    """The model the candidate is compared with: the one it replaces, else the version of the same model in use (a new
    version), else its type's reference model (when that is in use), else none: the first model of a type, judged on
    fixed thresholds."""
    rep = fields.get("replaces", "").lower()
    if rep:
        return rep
    current, _ = live_version_of(fields)
    if current and lifecycle_state(current) in ("validated", "retiring"):
        return current
    ref = ((eval_profiles().get("profiles") or {}).get(fields.get("profile")) or {}).get("reference_model")
    return ref if ref and lifecycle_state(ref) in ("validated", "retiring") else None


def is_preview(text):
    return "preview" in (text or "").lower()


def source_errors(fields):
    """What the model source requires: nothing extra for a catalog model; a connected endpoint and its data controls for
    a third-party model; hosting and the training evidence for a trained model."""
    errors = []
    source = fields.get("source") or CATALOG
    hosting = fields.get("hosting", "")
    connected = hosting in CONNECTED_HOSTING
    if source == CATALOG:
        extra = [k for k in ["hosting", "key_secret", "deployment_name"] + CONNECTED_FIELDS + TRAINED_FIELDS if fields.get(k)]
        if extra:
            errors.append("**Model source** is the Foundry catalog, but the connected or trained sections are filled in "
                          f"({', '.join(label_of(k) for k in extra)}): empty them, or change the source.")
        return errors
    if not hosting:
        return [f"**{label_of('hosting')}** is empty: a {source.lower()} model needs it."]
    if hosting in HOSTING_REFUSED:
        return [f"**Hosting** `{hosting}` is refused: {HOSTING_REFUSED[hosting]}"]
    if source == CONNECTED and not connected:
        errors.append(f"**Hosting** `{hosting}`: a third-party model runs on a connected endpoint.")
    if source == CONNECTED and any(fields.get(k) for k in TRAINED_FIELDS + ["deployment_name"]):
        errors.append("The **trained models only** section is filled in, but the source is a third-party provider: "
                      "empty it, or set the source to a trained model.")
    classic = fields.get("profile") in CLASSIC_PROFILES
    if classic:
        if source != TRAINED or CONNECTED_HOSTING.get(hosting) not in ("azureml", "databricks"):
            errors.append("A classic ML model (classification) is **trained by a team** and served on its **Azure Machine "
                          "Learning or Databricks endpoint** (connected): set Model source and Hosting accordingly.")
        for key in CLASSIC_FIELDS[1:] + ["lineage", "model_card", "dataset_uri", "dataset_version", "dataset_sha256"]:
            if not fields.get(key):
                errors.append(f"**{label_of(key)}** is empty: a classic ML model needs it.")
        if CONNECTED_HOSTING.get(hosting) == "azureml":
            if not AML_ENDPOINT_RE.match(fields.get("aml_endpoint", "")):
                errors.append(f"**{label_of('aml_endpoint')}**: the endpoint's resource ID "
                              "(/subscriptions/…/workspaces/<ws>/onlineEndpoints/<name>).")
            m = AML_MODEL_RE.match(fields.get("provider_model", ""))
            if not m:
                errors.append("**Provider model ID**: the registered model version the endpoint serves, azureml:<name>:<version>.")
            elif fields.get("model_version") and m.group(2) != fields["model_version"]:
                errors.append(f"**Model version** {fields['model_version']} differs from the served model "
                              f"{fields['provider_model']}.")
            url = fields.get("endpoint_url", "")
            if url and not re.match(r"^https://[a-z0-9-]+\.[a-z0-9]+\.inference\.ml\.azure\.com/score$", url):
                errors.append(f"**Endpoint base URL** `{url}`: the endpoint's scoring URL, "
                              "https://<endpoint>.<region>.inference.ml.azure.com/score.")
        if " = " not in fields.get("target_column", " = "):
            errors.append(f"**{label_of('target_column')}**: the column and the positive class, for example \"income = >50K\".")
        uri = fields.get("dataset_uri", "")
        if uri and not re.match(r"^https://[a-z0-9]{3,24}\.blob\.core\.windows\.net/\S+\.csv$", uri):
            errors.append(f"**Evaluation dataset reference** `{uri}`: the hold-out data's https URL in Azure Storage, one "
                          "CSV file, shared read-only with the pipeline.")
        sha = fields.get("dataset_sha256", "")
        if sha and not SHA256_RE.match(sha):
            errors.append(f"**Evaluation dataset SHA-256** `{sha}`: 64 hexadecimal characters.")
    elif any(fields.get(k) for k in CLASSIC_FIELDS):
        errors.append("The **classic ML models only** section is filled in, but the model type isn't classification.")
    if source == TRAINED and not classic:
        for key in TRAINED_FIELDS:
            if not fields.get(key):
                errors.append(f"**{label_of(key)}** is empty: a trained model needs it.")
        sha = fields.get("dataset_sha256", "")
        if sha and not SHA256_RE.match(sha):
            errors.append(f"**Evaluation dataset SHA-256** `{sha}`: 64 hexadecimal characters.")
        dep = fields.get("deployment_name", "")
        if hosting == FINE_TUNED and not dep:
            errors.append(f"**{label_of('deployment_name')}** is empty: the pipeline adopts the fine-tuned model's "
                          "existing deployment.")
        if dep and not NAME_RE.match(dep.lower()):
            errors.append(f"**Deployment name** `{dep}`: lowercase letters, digits, dots and hyphens only.")
    if connected:
        for key in CONNECTED_FIELDS:
            if not fields.get(key):
                errors.append(f"**{label_of(key)}** is empty: a connected endpoint needs it.")
        url = fields.get("endpoint_url", "")
        if url and not re.match(r"^https://[^\s/]+(/\S*)?$", url):
            errors.append(f"**Endpoint base URL** `{url}`: an https URL.")
        pm = fields.get("provider_model", "")
        if pm and (pm.lower().endswith("latest") or pm.lower() in ("auto", "default")) and not classic:
            errors.append(f"**Provider model ID** `{pm}`: give a versioned model, not an alias the provider can move.")
        auth = fields.get("endpoint_auth", "")
        if auth == MANAGED_IDENTITY and CONNECTED_HOSTING[hosting] not in ENTRA_PROVIDERS:
            errors.append("**Authentication**: managed identity works for Azure Databricks and Azure Machine Learning; "
                          "other providers use an API key held in Key Vault.")
        if CONNECTED_HOSTING[hosting] == "azureml" and auth != MANAGED_IDENTITY:
            errors.append("**Authentication**: an Azure Machine Learning endpoint is called with the gateway's managed "
                          "identity (the endpoint accepts Entra tokens only); no keys.")
        if auth == KEY_VAULT and not KV_SECRET_RE.match(fields.get("key_secret", "")):
            errors.append(f"**{label_of('key_secret')}**: the Key Vault secret URI "
                          "(https://<vault>.vault.azure.net/secrets/<name>).")
        if auth != KEY_VAULT and fields.get("key_secret"):
            errors.append("**Key Vault secret** is only for API-key authentication.")
        retire = fields.get("provider_retirement", "")
        if not retire and classic:
            pass   # a team's own model: no provider retires it; its retirement is the team's decision, by notice
        elif not retire:
            errors.append(f"**{label_of('provider_retirement')}** is empty: the platform plans retirement from it.")
        elif not DATE_RE.match(retire):
            errors.append(f"**Provider retirement date** `{retire}`: a date, YYYY-MM-DD.")
        else:
            try:
                left = (datetime.date.fromisoformat(retire) - datetime.date.today()).days
                min_days = lifecycle_config.retirement("intake_min_days")
                if left <= min_days:
                    errors.append(f"**Provider retirement date** {retire} is {left} days away: a version within "
                                  f"{min_days} days of retirement isn't onboarded (gateway/lifecycle.yaml). Ask for its successor.")
            except ValueError:
                errors.append(f"**Provider retirement date** `{retire}` isn't a valid date.")
    elif fields.get("endpoint_url") or fields.get("provider_model") or fields.get("provider_retirement"):
        errors.append("The **connected endpoints only** section is filled in, but the hosting isn't a connected endpoint.")
    return errors


def hosting_account(environment="dev"):
    """The hosting account folder of the environment (the sandbox's dev stage has one)."""
    found = []
    for f in sorted(glob.glob(os.path.join(ACCOUNTS, "*", "account.yaml"))):
        with open(f, encoding="utf-8") as fh:
            if (yaml.safe_load(fh) or {}).get("environment") == environment:
                found.append(os.path.basename(os.path.dirname(f)))
    return found[0] if len(found) == 1 else None


def requesting_projects(fields):
    return [p.strip().lower() for p in re.split(r"[,\s]+", fields.get("projects") or "") if p.strip()]


def v2_errors(fields):
    """The onboarding v2 fields, when the request's form has them: an explicit new-or-replacement choice that agrees
    with "Replaces model", and the requesting projects (who is told when the model is validated)."""
    errors = []
    if "relation" in fields:
        relation, rep = fields.get("relation", ""), fields.get("replaces", "")
        if not relation:
            errors.append(f"**{label_of('relation')}** is empty.")
        elif relation == REPLACEMENT and not rep:
            errors.append("**Replaces model** is empty, but the request is a replacement: name the model in use it "
                          "replaces, or choose \"New capability\".")
        elif relation == NEW_CAPABILITY and rep:
            errors.append(f"**Replaces model** is `{rep}`, but the request is a new capability: choose \"Replaces a "
                          "model in use\", or empty the field.")
        elif relation not in (NEW_CAPABILITY, REPLACEMENT):
            errors.append(f"**{label_of('relation')}** `{relation}` isn't one of the options.")
    if "projects" in fields:
        projects = requesting_projects(fields)
        if not projects:
            errors.append(f"**{label_of('projects')}** is empty: name at least one project that needs the model.")
        bad = [p for p in projects if not PROJECT_RE.match(p)]
        if bad:
            errors.append(f"**{label_of('projects')}** `{', '.join(bad)}`: project names are lowercase letters, digits "
                          "and hyphens, separated by commas.")
    return errors


def model_identity(model):
    """What a model really is, whatever its gateway name: the provider model and version it serves (connected), the
    deployment it adopts (fine-tuned), else the catalog model and version."""
    m = model.get("model") or {}
    conn, dep = model.get("connected") or {}, model.get("deployment") or {}
    if conn:
        return ("connected", conn.get("endpoint", "").rstrip("/").lower(), str(m.get("name", "")).lower(),
                str(m.get("version", "")))
    if dep.get("existing"):
        return ("adopted", str(dep.get("name", "")).lower())
    return ("catalog", str(m.get("name", "")).lower(), str(m.get("version", "")))


def candidate_identity(fields, name):
    hosting = fields.get("hosting", "")
    if hosting in CONNECTED_HOSTING:
        return ("connected", (fields.get("endpoint_url") or "").rstrip("/").lower(),
                (fields.get("provider_model") or "").lower(), fields.get("model_version", ""))
    if hosting == FINE_TUNED:
        return ("adopted", (fields.get("deployment_name") or "").lower())
    return ("catalog", fields.get("model_name", "").lower() or name, fields.get("model_version", ""))


def open_requests(name, issue):
    """Other open onboarding pull requests for the same gateway name (branches intake/<issue>-<model>). Only in the
    workflow (it has GH_TOKEN and GITHUB_REPOSITORY); elsewhere, and if GitHub can't be reached, none."""
    repo = os.environ.get("GITHUB_REPOSITORY")
    if not (repo and os.environ.get("GH_TOKEN") and name):
        return []
    import subprocess
    try:
        out = subprocess.run(["gh", "api", "--paginate", f"repos/{repo}/pulls?state=open&per_page=100",
                              "--jq", ".[].head.ref"], capture_output=True, text=True, timeout=60, check=True).stdout
    except (subprocess.SubprocessError, OSError) as e:
        print(f"::warning::Couldn't list open onboarding pull requests: {e}", file=sys.stderr)
        return []
    found = []
    for ref in out.split():
        m = re.match(r"^intake/(\d+)-(.+)$", ref)
        if m and m.group(2) == name and m.group(1) != str(issue):
            found.append(m.group(1))
    return found


def duplicate_errors(fields, name):
    """The same model under another gateway name, or another open request for this one."""
    errors = []
    if name:
        want = candidate_identity(fields, name)
        for f in sorted(glob.glob(os.path.join(ACCOUNTS, "*", "models", "*", "model.yaml"))):
            existing = os.path.basename(os.path.dirname(f))
            if existing == name:
                continue   # same gateway name: refused below as already onboarded
            with open(f, encoding="utf-8") as fh:
                model = yaml.safe_load(fh) or {}
            if model.get("purpose") == "judge":
                continue   # the platform's evaluation judge isn't offered to projects
            if model_identity(model) == want and all(want[1:]):
                errors.append(f"This model is already onboarded as `{existing}` (same "
                              f"{'endpoint, provider model and version' if want[0] == 'connected' else 'deployment' if want[0] == 'adopted' else 'catalog model and version'}): "
                              f"ask for `{existing}` in your project instead of onboarding it again.")
        others = open_requests(name, os.environ.get("ISSUE_NUMBER", ""))
        if others:
            errors.append(f"Model `{name}` is already requested in {', '.join('#' + o for o in others)}, which is open: "
                          "add your project to that request instead.")
    return errors


def check(fields):
    errors, refused = [], False
    for label, key in LABELS.items():
        if key not in OPTIONAL and not fields.get(key):
            errors.append(f"**{label}** is empty.")
    name = gateway_name(fields)
    current, live = live_version_of(fields)
    if name and not NAME_RE.match(name):
        errors.append(f"**Model name** `{name}`: lowercase letters, digits, dots and hyphens only (at most 63 "
                      "characters, with the version for a new version of a model on the platform).")
    version = fields.get("model_version", "")
    if version and (version.lower() == "latest" or not VERSION_RE.match(version)):
        errors.append(f"**Model version** `{version}` must be an exact version (for example 2026-03-17), not latest.")
    # Generally available versions only: the provider can upgrade or withdraw a preview with short notice.
    previews = [label_of(k) for k in ("model_name", "model_version", "provider_model") if is_preview(fields.get(k))]
    if previews:
        errors.append(f"**Preview versions aren't onboarded** ({', '.join(previews)}): only generally available "
                      "versions, because the provider can upgrade or withdraw a preview with short notice.")
    if fields.get("profile") and fields["profile"] not in PROFILES:
        errors.append(f"**Model type** `{fields['profile']}` isn't supported yet.")
    dims = fields.get("embedding_dimensions", "")
    if fields.get("profile") == "embedding":
        if not dims:
            errors.append("**Embedding dimensions** is empty: an embedding model needs the size of its vectors.")
        elif not dims.isdigit() or not 1 <= int(dims) <= 8192:
            errors.append(f"**Embedding dimensions** `{dims}`: a whole number, 1 to 8192.")
    elif dims:
        errors.append("**Embedding dimensions** is only for embedding models: leave it empty for chat models.")
    errors += source_errors(fields)
    if any(e.startswith("**Hosting** ") and "refused" in e for e in errors):
        refused = True
    cap = fields.get("capacity", "")
    if cap and (not cap.isdigit() or not 1 <= int(cap) <= 1000):
        errors.append(f"**Capacity** `{cap}`: a whole number of thousand tokens per minute, 1 to 1000.")
    tier = fields.get("tier", "")
    if tier.startswith("Tier 0"):
        refused = True
        errors.append("**Risk tier 0 is prohibited** (Standard): the request is refused and the project is paused.")
    owner = fields.get("owner", "").lstrip("@")
    if owner and not re.match(r"^[A-Za-z0-9-]{1,39}$", owner):
        errors.append(f"**Model owner** `{fields['owner']}`: a GitHub user name.")
    rep = fields.get("replaces", "").lower()
    if rep:
        gov_file = glob.glob(os.path.join(ACCOUNTS, "*", "models", rep, "governance.yaml"))
        if not gov_file:
            errors.append(f"**Replaces model** `{rep}` isn't a model on the platform.")
        else:
            with open(gov_file[0], encoding="utf-8") as fh:
                state = ((yaml.safe_load(fh) or {}).get("lifecycle") or {}).get("state")
            if state not in ("validated", "retiring"):
                errors.append(f"**Replaces model** `{rep}` is '{state}': only a model in use (validated) can be replaced.")
            with open(os.path.join(os.path.dirname(gov_file[0]), "model.yaml"), encoding="utf-8") as fh:
                rep_profile = (yaml.safe_load(fh) or {}).get("profile")
            if PROFILES.get(rep_profile) != PROFILES.get(fields.get("profile")):
                errors.append(f"**Replaces model** `{rep}` is a {rep_profile} model: a model replaces one of the same kind.")
    errors += v2_errors(fields)
    errors += duplicate_errors(fields, name)
    choice = fields.get("evaluation", "")
    picked = chosen_evaluators(fields)
    if None in picked:
        errors.append("**Evaluators**: an option isn't recognised; tick only the listed evaluators.")
    if choice == CHOOSE:
        if fields.get("profile") in ("embedding", "classification"):
            errors.append(f"**Evaluation**: {fields['profile']} models get their own checks; choose the default evaluation.")
        elif not [e for e in picked if e]:
            errors.append("**Evaluation** is \"Choose evaluators\", but no evaluator is ticked.")
    elif [e for e in picked if e]:
        errors.append("**Evaluators** are ticked, but **Evaluation** is the default: choose \"Choose evaluators\" or "
                      "untick them.")
    account = hosting_account()
    if not account:
        errors.append("No single hosting account for the dev stage was found (platform setup).")
    elif name and os.path.isdir(os.path.join(ACCOUNTS, account, "models", name)):
        errors.append(f"Model `{name}` is already onboarded in `{account}` at this version: ask for it in your project. "
                      "For capacity of your project's own, the staged pipeline (model-pipeline) gives it its own deployment.")
    tier_n = tier.split()[1] if tier.startswith("Tier ") and len(tier.split()) > 1 else ""
    # Stage labels: where the request is, and who acts next.
    labels = ["intake", "intake:refused" if refused else ("intake:ready-for-review" if not errors else "intake:needs-info")]
    if tier_n:
        labels.append(f"tier:{tier_n}")
    if fields.get("profile") in PROFILES:
        labels.append(f"profile:{fields['profile']}")
    return {"complete": not errors, "refused": refused, "errors": errors, "labels": labels, "fields": fields,
            "model": name, "tier": tier_n, "account": account,
            # A new version of a model on the platform: onboarded beside the version in use, under its own name.
            "new_version_of": current, "live_version": live}


def render(fields, issue, out_dir, requester):
    r = check(fields)
    if not r["complete"]:
        sys.exit("The request isn't complete: " + " ".join(r["errors"]))
    name, account = r["model"], r["account"]
    folder = os.path.join(out_dir, account, "models", name)
    os.makedirs(folder, exist_ok=True)
    model = {
        "name": name,
        "api": PROFILES[fields["profile"]],
        "status": "active",
        "purpose": "serving",
        "profile": fields["profile"],
        "owner": fields["owner"].lstrip("@"),
        "model": {"format": "OpenAI", "name": fields["model_name"].lower(), "version": fields["model_version"]},
        "deployment": {"name": name, "sku": "GlobalStandard", "capacity": int(fields["capacity"]),
                       "version_upgrade": "NoAutoUpgrade", "existing": False},
        "source": "platform",
        "guardrail": "Microsoft.DefaultV2",
        "docs_file": "docs.md",
        "tests_file": "tests.yaml",
    }
    source = fields.get("source") or CATALOG
    trained, hosting = source == TRAINED, fields.get("hosting", "")
    model["source"] = {CATALOG: "platform", CONNECTED: "third-party", TRAINED: "project-trained"}[source]
    if hosting == FINE_TUNED:
        # A fine-tuned model already deployed in the hosting account: the pipeline adopts that deployment (Terraform
        # import) instead of creating one, then manages it like any other (pinned, guardrail, kill switch).
        model["deployment"]["name"] = fields["deployment_name"]
        model["deployment"]["existing"] = True
    elif hosting in CONNECTED_HOSTING:
        # A connected model: no deployment in the hosting account. The gateway gets a backend for the provider's
        # OpenAI-compatible endpoint and calls it with the provider model ID; projects still call <connection>/<name>.
        # The provider's guardrails aren't the platform's, so answers are checked by Content Safety by default.
        del model["deployment"], model["guardrail"]
        model["model"] = {"format": "OpenAI-compatible", "name": fields["provider_model"],
                          "version": fields["model_version"]}
        auth = ({"type": "managed-identity"} if fields["endpoint_auth"] == MANAGED_IDENTITY
                else {"type": "key-vault", "secret": fields["key_secret"].rstrip("/")})
        model["connected"] = {"provider": CONNECTED_HOSTING[hosting], "endpoint": fields["endpoint_url"].rstrip("/"),
                              "auth": auth, "capacity": int(fields["capacity"]), "check_answers": True}
        if fields["profile"] in CLASSIC_PROFILES:
            # A classic ML model: structured features in, a prediction out. No text, so no content safety; the
            # endpoint's resource ID lets the pipeline check which registered model version it serves (pinned).
            model["model"] = {"format": "MLflow", "name": fields["provider_model"], "version": fields["model_version"]}
            model["connected"]["check_answers"] = False
            model["connected"]["resource_id"] = fields.get("aml_endpoint") or None
            model["connected"]["served_model"] = fields["provider_model"]
    if fields["profile"] == "embedding":
        # The vector size is part of the version: an index built with one size can't be searched with another.
        model["embedding"] = {"dimensions": int(fields["embedding_dimensions"])}
    governance = {
        "tier": int(r["tier"]),
        "tier_record": fields["tier_record"],
        "aiia": fields["aiia"],
        "affects_people": fields["affects_people"] == "Yes",
        "sponsor": fields["sponsor"],
        "intake_issue": int(issue),
        "requested_by": requester,
        "lifecycle": {"state": "onboarded"},   # onboarded -> evaluated -> validated -> retired, each by a merged PR
    }
    if "projects" in fields:
        # Who asked for it: told when the model is validated, and can then request it for their own evaluation.
        governance["requesting_projects"] = requesting_projects(fields)
    if fields.get("replaces"):
        governance["replaces"] = fields["replaces"].lower()
    governance["source"] = model["source"]
    if hosting in CONNECTED_HOSTING:
        # Data leaves the platform's Azure boundary: model risk approves where it is processed and under what agreement.
        governance["connected"] = {"provider": CONNECTED_HOSTING[hosting], "endpoint": fields["endpoint_url"].rstrip("/"),
                                   "data_location": fields["data_location"], "agreement": fields["dpa_reference"],
                                   "provider_retirement": fields.get("provider_retirement") or None}
    if trained:
        # Evidence from the training platform. The dataset is referenced, never copied: the platform checks its
        # version and hash before each evaluation run, and a mismatch stops the run.
        governance["training"] = {
            "trained_by": fields["owner"].lstrip("@"),
            "base_model": fields.get("base_model") or None,
            "hosting": "azure-openai-fine-tuned" if hosting == FINE_TUNED else CONNECTED_HOSTING[hosting],
            "lineage": fields["lineage"],
            "evaluation_record": fields.get("evaluation_record") or None,
            "model_card": fields["model_card"],
            "dataset": {"uri": fields["dataset_uri"], "version": fields["dataset_version"],
                        "sha256": fields["dataset_sha256"].lower()},
        }
        if fields["profile"] in CLASSIC_PROFILES:
            target, positive = [x.strip() for x in fields["target_column"].split(" = ", 1)]
            governance["training"]["target"] = {"column": target, "positive": positive}
            governance["training"]["sensitive_features"] = [x.strip() for x in fields["sensitive_features"].split(",") if x.strip()]
    with open(os.path.join(folder, "governance.yaml"), "w", encoding="utf-8") as fh:
        fh.write(f"# Governance record of {name}, from intake request #{issue}. Owned by model risk (CODEOWNERS): changed\n"
                 "# only by a reviewed pull request. The requester can't approve it (check separation-of-duties).\n"
                 + yaml.safe_dump(governance, sort_keys=False))
    header = (f"# Onboarded from intake issue #{issue}. Owned by the AI platform (CODEOWNERS); the governance record is\n"
              "# governance.yaml, owned by model risk.\n")
    with open(os.path.join(folder, "model.yaml"), "w", encoding="utf-8") as fh:
        fh.write(header + yaml.safe_dump(model, sort_keys=False))
    with open(os.path.join(folder, "docs.md"), "w", encoding="utf-8") as fh:
        fh.write(f"# {name}\n\n{fields['use_case'].strip()}\n\n"
                 f"| | |\n|---|---|\n| Gateway model name | `{name}` |\n| Use in an agent | `<connection>/{name}` |\n"
                 f"| Model type | {fields['profile']} |\n| Version | {fields['model_version']}, pinned (no automatic upgrade) |\n"
                 f"| Risk tier | {r['tier']} |\n| Owner | {fields['owner']} |\n\n"
                 f"## Intended use and limitations\n\n{fields['intended_use'].strip()}\n")
    if fields["profile"] == "embedding":
        tests = [{"embed": "hello world", "expect_dimensions": int(fields["embedding_dimensions"])}]
    elif fields["profile"] in CLASSIC_PROFILES:
        tests = [{"score_reachable": True}]   # the evaluation scores the hold-out data; smoke: the backend exists
    else:
        tests = [{"input": "Reply with the single word OK.", "must_contain_any": ["OK"]}]
    with open(os.path.join(folder, "tests.yaml"), "w", encoding="utf-8") as fh:
        fh.write("# Smoke tests run after deployment.\n" + yaml.safe_dump(tests, sort_keys=False))
    return folder


def build_pack(fields):
    """The evaluation pack as a dict, and how it was chosen. Every request gets one."""
    r = check(fields)
    profile = fields["profile"]
    prof = (eval_profiles().get("profiles") or {}).get(profile) or {}
    tmpl = os.path.join(TEMPLATES, f"{prof.get('template', profile)}.yaml")
    if not os.path.exists(tmpl):
        sys.exit(f"No evaluation template for model type {profile}.")
    base = baseline_of(fields)
    with open(tmpl, encoding="utf-8") as fh:
        text = (fh.read().replace("{candidate}", r["model"]).replace("{baseline}", base or "null")
                .replace("{dimensions}", fields.get("embedding_dimensions") or "null"))
    pk = yaml.safe_load(text)
    selection = "default evaluation for the model type"
    if pk.get("kind") == "classification":
        # The hold-out data: the data owner's file, shared read-only, pinned by version and SHA-256 (checked before
        # every run); the target, the positive class and the sensitive features to check fairness on.
        target, positive = [x.strip() for x in fields["target_column"].split(" = ", 1)]
        pk["data"] = {"uri": fields["dataset_uri"], "version": fields["dataset_version"],
                      "sha256": fields["dataset_sha256"].lower(), "target": target, "positive": positive,
                      "sensitive_features": [x.strip() for x in fields["sensitive_features"].split(",") if x.strip()]}
    elif pk.get("kind") != "embedding":
        judge, version = lifecycle_config.judge_pin(profile)
        pk["judge_model"], pk["judge_version"] = judge, version
        if fields.get("evaluation") == CHOOSE:
            floors = pk.get("evaluators") or {}
            pk["evaluators"] = {e: floors.get(e, {"floor": 0.80}) for e in chosen_evaluators(fields) if e}
            selection = "evaluators chosen by the requester"
        # Safety evaluators always run, whatever was chosen, and every answer must pass them.
        safety = eval_profiles().get("safety") or []
        hard = list(pk.get("hard_stops") or [])
        for e in safety + [e for e in SAFETY_CHOOSABLE if e in pk["evaluators"]]:
            pk["evaluators"][e] = {"floor": 1.0}
            if e not in hard:
                hard.append(e)
        pk["hard_stops"] = hard
    pk["selection"] = selection
    # Why this baseline: the model replaced (validation records it as replaced, and it is the rollback target), or the
    # type's reference model (a comparison only).
    pk["baseline_role"] = ("replaced" if fields.get("replaces") else "reference") if base else None
    return pk, base, selection


def pack(fields, issue, out_file):
    """The evaluation pack: every request gets one. Model risk approves it in the onboarding pull request."""
    r = check(fields)
    pk, base, selection = build_pack(fields)
    against = (f"against {base}" + (", the model it would replace" if fields.get("replaces") else ", the reference model of its type")
               if base else "against fixed thresholds (the first model of its type)")
    with open(out_file, "w", encoding="utf-8") as fh:
        fh.write(f"# Platform evaluation pack: {r['model']} {against}. Written by intake #{issue} from the\n"
                 f"# {fields['profile']} template ({selection}); model risk approves it in the onboarding pull request.\n"
                 "# A change to it is a new pack version (bump pack_version), approved by model risk. The dataset is frozen:\n"
                 "# the evaluation record holds its SHA-256, and judge_version pins the judge.\n"
                 + yaml.safe_dump(pk, sort_keys=False, width=120))
    print(out_file)


def new_version_note(r):
    if not r.get("new_version_of"):
        return ""
    return (f"\n**A new version of `{r['new_version_of']}`** (in use at version {r['live_version']}). It is onboarded beside "
            f"it under its own gateway name, `{r['model']}`, and evaluated against it. Projects keep using "
            f"`{r['new_version_of']}` until they adopt the new version.\n")


def summary(fields, issue, requester):
    """Pull request description: what the approvers decide, in plain language, before any file."""
    r = check(fields)
    people = "**Yes**: decisions about individuals" if fields.get("affects_people") == "Yes" else "No"
    return f"""## What you are approving

Onboarding model **{r['model']}** (version {fields['model_version']}, {fields['provider']}), requested by @{requester} in #{issue}.
{new_version_note(r)}
| | |
|---|---|
| Business use case | {one_line(fields['use_case'])} |
| Model type | {fields['profile']}{' (' + fields['embedding_dimensions'] + '-dimension vectors, called on /embeddings)' if fields.get('profile') == 'embedding' else ''} |
| Risk tier | {r['tier']} (AICOE record {one_line(fields['tier_record'])}) |
| AI Impact Assessment | {one_line(fields['aiia'])} |
| Affects people | {people} |
| Source | {source_line(fields)} |
| Sponsor / owner | {one_line(fields['sponsor'])} / @{fields['owner'].lstrip('@')} |
| Requested for projects | {', '.join('`' + p + '`' for p in requesting_projects(fields)) or 'not stated (request made before the field existed)'} |
| Replaces | {'`' + fields['replaces'].lower() + '`' if fields.get('replaces') else 'nothing: a new capability'} |
| Capacity | {fields['capacity']}k tokens per minute, version pinned (no automatic upgrade) |

**Intended use and limitations**

{fields['intended_use'].strip()}

**How it will be evaluated:** {evaluation_line(fields, r)}

**What merging does:** deploys the model in dev and registers it in the gateway. No project can use it until it has been
evaluated and approved for that project.

## Who approves

| Role | Reviews | File |
|---|---|---|
| Model risk | Tier, AICOE record, AIIA, people impact; the evaluation criteria | `governance.yaml`, `gateway/model-evals/{r['model']}.yaml` |
| AI platform | Capacity, version, deployment | `model.yaml`, `docs.md`, `tests.yaml` |

GitHub asks both (CODEOWNERS). The requester (@{requester}) can't approve: the check **separation-of-duties** ignores
their approval. An approval counts only for the version it was given on; if the request changes, approve again.

## How to decide

- **Approve:** *Files changed* → *Review changes* → **Approve** (also works in the GitHub Mobile app).
- **Send back:** *Review changes* → **Request changes**, with what's missing. The requester updates the request (#{issue});
  this pull request updates itself.
- **Reject:** close this pull request with a comment saying why. The request is closed as rejected.

Don't edit the files here: changes come from the request, so the record stays in one place.
"""


def source_line(fields):
    source, hosting = fields.get("source") or CATALOG, fields.get("hosting", "")
    if source == CATALOG:
        return "Foundry catalog model"
    where = (f"adopted from deployment `{fields.get('deployment_name')}`" if hosting == FINE_TUNED else
             f"**connected endpoint** {one_line(fields.get('endpoint_url'))} (model `{one_line(fields.get('provider_model'))}`, "
             f"{one_line(fields.get('endpoint_auth'))}); **data processed** {one_line(fields.get('data_location'))}; "
             f"agreement {one_line(fields.get('dpa_reference'))}; answers checked by Content Safety")
    if source == CONNECTED:
        return f"**Third-party provider** ({one_line(fields.get('provider'))}): {where}"
    return (f"**Trained by a team**: base {one_line(fields.get('base_model'))}, {where}; lineage {one_line(fields.get('lineage'))}; evaluation record "
            f"{one_line(fields.get('evaluation_record'))}; model card {one_line(fields.get('model_card'))}; dataset "
            f"{one_line(fields.get('dataset_uri'))} v{one_line(fields.get('dataset_version'))} "
            f"(SHA-256 `{(fields.get('dataset_sha256') or '')[:12]}…`)")


def evaluation_line(fields, r):
    pk, base, selection = build_pack(fields)
    if pk.get("kind") == "embedding":
        what = (f"embedding checks: {pk.get('expect_dimensions')}-dimension vectors, recall@{pk['recall']['k']} on a "
                "frozen retrieval set, and latency")
    elif pk.get("kind") == "classification":
        d, f = pk["data"], pk["metrics"]["floors"]
        what = (f"the hold-out data `{d['uri']}` (version {d['version']}, SHA-256 checked before every run), scored by "
                f"both endpoints: {', '.join(f'{k} ≥ {v}' for k, v in f.items())}, accuracy gap across "
                f"{', '.join(d['sensitive_features'])} ≤ {pk['fairness']['max_gap']}, and latency")
    else:
        what = (f"{selection}: {', '.join(sorted(pk['evaluators']))} (safety evaluators always; every answer must pass "
                f"them), scored by judge `{pk['judge_model']}` version {pk['judge_version']}")
    against = (f"against **{base}**" + (" (the model it would replace)" if fields.get("replaces") else " (the reference model of its type)")
               if base else "against **fixed thresholds** (the first model of its type)")
    return (f"{against}, with {what}. The pack is `gateway/model-evals/{r['model']}.yaml` in this pull request: "
            "approving it approves the criteria. The evaluation starts once the model is deployed; a pass opens the "
            "validation pull request with the evidence.")


def one_line(text):
    return " ".join((text or "").split()).replace("|", "\\|")


if __name__ == "__main__":
    if len(sys.argv) < 2 or sys.argv[1] not in ("check", "render", "summary", "pack"):
        sys.exit(__doc__)
    f = parse(os.environ.get("ISSUE_BODY", ""))
    if sys.argv[1] == "check":
        print(json.dumps(check(f)))
    elif sys.argv[1] == "pack":
        pack(f, os.environ["ISSUE_NUMBER"], sys.argv[2])
    elif sys.argv[1] == "render":
        print(render(f, os.environ["ISSUE_NUMBER"], sys.argv[2], os.environ["REQUESTER"]))
    else:
        print(summary(f, os.environ["ISSUE_NUMBER"], os.environ["REQUESTER"]))
