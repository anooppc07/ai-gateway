"""Writes the four onboarding forms from the original single form, so every label stays identical."""
import copy, sys, yaml
src, out = sys.argv[1], sys.argv[2]
d = yaml.safe_load(open(src))
B = {(b.get("id") or f"md{i}"): b for i, b in enumerate(d["body"])}

def f(i, required=None, **ch):
    b = copy.deepcopy(B[i])
    b["attributes"].update(ch)
    if required is not None:
        b.setdefault("validations", {})["required"] = required
    return b

def md(text):
    return {"type": "markdown", "attributes": {"value": text}}

def intro(what):
    return md(what + "\n\n"
              "Fill in every field shown. The platform checks the request and opens a pull request; model risk and the AI\n"
              "platform approve it (not you). Nothing reaches Azure until it is merged.\n\n"
              "**Already on the platform?** Ask for the same model and version with your project: your project gets its own\n"
              "deployment of it, with the capacity you ask for.\n\n"
              "**After raising it:** answers are changed by editing the request's text (the form isn't shown again); type an\n"
              "option exactly as it was offered.")

GOV = ["capacity", "owner", "sponsor", "use_case", "intended_use", "tier", "tier_record", "aiia", "affects_people"]
REL = ["relation", "replaces", "projects"]
EVAL_CHAT = "How the model is evaluated before it can be approved for use. The default evaluation of its type is maintained by the platform and model risk. Safety evaluators (violence, sexual, self-harm, hate and unfairness) always run."
ENDPOINT = ["endpoint_url", "provider_model", "endpoint_auth", "key_secret", "data_location", "dpa_reference"]
TRAINED = ["base_model", "lineage", "evaluation_record", "model_card", "dataset_uri", "dataset_version", "dataset_sha256"]

forms = {
 "chat": {
  "name": "1. Chat model (Foundry catalog)",
  "description": "A chat or reasoning model from the Microsoft Foundry catalog, such as gpt-5.4-mini.",
  "body": [intro("**Chat model from the Foundry catalog** (general-purpose or reasoning)."),
           f("model_name"), f("model_version"),
           f("profile", options=["general-purpose", "reasoning"],
             description="Chooses the evaluation: general-purpose for everyday tasks, reasoning for multi-step problem solving."),
           *[f(i) for i in REL], f("evaluation", description=EVAL_CHAT), f("evaluators"), *[f(i) for i in GOV]]},
 "embedding": {
  "name": "2. Embedding model (Foundry catalog)",
  "description": "An embedding model from the Microsoft Foundry catalog, such as text-embedding-3-large.",
  "body": [intro("**Embedding model from the Foundry catalog**: it turns text into vectors for search and retrieval. It is\n"
                 "always evaluated with the embedding checks: vector size, retrieval recall, latency and tokens."),
           f("model_name", placeholder="text-embedding-3-large",
             description="The provider's model name, as deployed (for example text-embedding-3-large)."),
           f("model_version", placeholder="1", description='The exact version to pin (for example 1). "latest" or an empty version is refused.'),
           f("profile", options=["embedding"], default=0, description="Embedding models are evaluated with the embedding checks."),
           f("embedding_dimensions", required=True, placeholder="3072",
             description="The size of the vectors the model returns (for example 3072 for text-embedding-3-large). It is part of the model's version: indexes built with one size can't be searched with another."),
           *[f(i) for i in REL], *[f(i) for i in GOV]]},
 "connected": {
  "name": "3. Connected model (a provider's endpoint)",
  "description": "A provider's model called through the gateway: Azure Databricks Model Serving, Google Gemini, or another OpenAI-compatible endpoint.",
  "body": [intro("**Connected model**: it runs on the provider's endpoint, outside the platform's Foundry account, and projects\n"
                 "call it through the gateway like any platform model (same kill switch, token limits and content safety)."),
           f("model_name", placeholder="gemini-2.5-flash", description="The model's name on the platform (for example gemini-2.5-flash)."),
           f("model_version", placeholder="001", description="The provider's exact version or snapshot (for example 001). An alias the provider can move is refused."),
           f("source", options=["Third-party provider (connected)"], default=0, description="This form is for third-party models."),
           f("profile", options=["general-purpose", "reasoning", "embedding"]),
           f("embedding_dimensions", description="Embedding models only: the size of the vectors the model returns. Leave empty for chat models."),
           *[f(i) for i in REL],
           f("evaluation", description="Chat models: " + EVAL_CHAT + " Embedding models get the embedding checks: keep the default."),
           f("evaluators"), *[f(i) for i in GOV],
           md("### The endpoint\nA connected model runs outside the platform's Azure boundary: prompts and answers go to the provider. Model risk\n"
              "reviews where the data is processed and the agreement that covers it. Keys are never put here: give the Key Vault\n"
              "secret that holds the key."),
           f("hosting", required=True, label="Hosting (connected and trained models)",
             options=["Connected endpoint: Azure Databricks Model Serving", "Connected endpoint: Google Gemini API or Vertex AI",
                      "Connected endpoint: other OpenAI-compatible endpoint"],
             description="The provider's endpoint, called through the gateway: agents use <connection>/<model>."),
           *[f(i, required=(i not in ("key_secret",))) for i in ENDPOINT],
           f("provider_retirement", required=True)]},
 "trained": {
  "name": "4. Team-trained model (fine-tuned or classic ML)",
  "description": "A model a team trained or fine-tuned: a fine-tuned Azure OpenAI model, or a classic ML model on the team's Azure ML or Databricks endpoint.",
  "body": [intro("**Team-trained model**: a fine-tuned Azure OpenAI model deployed in the hosting account, or a classic\n"
                 "(tabular) ML model served on the team's Azure Machine Learning or Databricks endpoint. The platform onboards the\n"
                 "finished model; the evidence of how it was trained and tested comes with it. Test data is never uploaded here."),
           f("model_name", placeholder="income-clf-v3", description="The model's name on the platform (for example income-clf-v3)."),
           f("model_version", placeholder="3", description="The exact version to pin (for an Azure ML model, its registered version)."),
           f("source", options=["Trained or fine-tuned by a team"], default=0, description="This form is for team-trained models."),
           f("profile", options=["general-purpose", "reasoning", "classification"],
             description="classification: a classic (tabular) ML model, such as a scikit-learn or XGBoost classifier. general-purpose or reasoning: a fine-tuned chat model."),
           *[f(i) for i in REL],
           f("evaluation", description="Fine-tuned chat models: " + EVAL_CHAT + " Classic ML models get their own checks: keep the default."),
           f("evaluators"), *[f(i) for i in GOV],
           md("### Hosting"),
           f("hosting", required=True,
             options=["Fine-tuned Azure OpenAI model, deployed in the hosting account",
                      "Connected endpoint: Azure Machine Learning online endpoint", "Connected endpoint: Azure Databricks Model Serving"],
             description="Fine-tuned Azure OpenAI: the pipeline adopts its existing deployment. Classic ML: the team's endpoint, called through the gateway."),
           f("deployment_name", description="Fine-tuned Azure OpenAI models only: the existing deployment, which the pipeline adopts (it isn't recreated)."),
           md("### Training evidence\nFine-tuned models: every field. Classic ML models: lineage, model card and the evaluation dataset (base model and\n"
              "originating evaluation record don't apply). Give an immutable, versioned dataset reference and its SHA-256: the\n"
              "platform checks it before each evaluation run."),
           *[f(i) for i in TRAINED],
           md("### Classic ML models only: the endpoint and the hold-out data\nThe hold-out data stays with its owner, shared read-only with the platform's pipeline (Storage Blob Data Reader on\n"
              "the container, or Delta Sharing); the evaluation dataset reference above is its https URL (one CSV file). The\n"
              "endpoint must accept only Microsoft Entra tokens (Azure ML: auth mode aad_token), and the gateway's managed\n"
              "identity needs permission to score on it."),
           *[f(i) for i in ["endpoint_url", "provider_model", "endpoint_auth", "data_location", "dpa_reference",
                            "aml_endpoint", "target_column", "sensitive_features"]]]},
}

class D(yaml.SafeDumper):
    pass
D.add_representer(str, lambda dp, s: dp.represent_scalar("tag:yaml.org,2002:str", s, style="|" if "\n" in s else None))
HEAD = ("# Onboarding request: {what}. One of four forms (chat, embedding, connected, team-trained); each asks only what\n"
        "# applies to its kind of model. The labels are the ones scripts/intake.py and scripts/deployment_request.py read\n"
        "# (\"### <label>\" in the request): keep them identical across the forms (built from one list: the original form).\n"
        "# The provider isn't asked: the intake derives it from the form and the hosting.\n")
WHAT = {"chat": "chat model from the Foundry catalog", "embedding": "embedding model from the Foundry catalog",
        "connected": "connected model (a provider's endpoint)", "trained": "team-trained model (fine-tuned or classic ML)"}
for k, form in forms.items():
    doc = {"name": form["name"], "description": form["description"], "title": "Onboard model: <model name>",
           "labels": ["intake"], "body": form["body"]}
    with open(f"{out}/model-onboarding-{k}.yml", "w") as fh:
        fh.write(HEAD.format(what=WHAT[k]))
        fh.write(yaml.dump(doc, Dumper=D, sort_keys=False, width=118, allow_unicode=True))
    print(k, sum(1 for b in form["body"] if b["type"] != "markdown"), "questions")
