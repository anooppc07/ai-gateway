locals {
  repo_root    = "${path.module}/../../.."
  accounts_dir = "${local.repo_root}/gateway/foundry-accounts"
  # The environment's coordinates, from the platform variables (GitHub environment variables).
  env = {
    gateway = {
      subscription_id  = var.apim_subscription_id
      resource_group   = var.apim_resource_group
      apim_name        = var.apim_name
      models_product   = var.models_product
      portal_anonymous = var.portal_anonymous
    }
  }

  # One entry per hosting account of this environment: the folder name is the Azure resource name.
  accounts = {
    for f in fileset(local.accounts_dir, "*/account.yaml") :
    dirname(f) => yamldecode(file("${local.accounts_dir}/${f}"))
    if yamldecode(file("${local.accounts_dir}/${f}")).environment == var.environment
  }

  # One entry per model: the folder name is the gateway model name, unique across all accounts.
  models = {
    for f in fileset(local.accounts_dir, "*/models/*/model.yaml") :
    basename(dirname(f)) => merge(yamldecode(file("${local.accounts_dir}/${f}")), {
      account = split("/", f)[0]
      # Governance record, a file of its own so model risk owns it (CODEOWNERS) and platform owns model.yaml.
      governance        = try(yamldecode(file("${local.accounts_dir}/${dirname(f)}/governance.yaml")), null)
      governance_inline = try(yamldecode(file("${local.accounts_dir}/${f}")).governance, null) != null
      # APIM resource names allow no dots: gpt-5.4-mini -> gpt-5-4-mini
      key        = replace(basename(dirname(f)), ".", "-")
      backend_id = replace("model-${split("/", f)[0]}-${yamldecode(file("${local.accounts_dir}/${f}")).deployment.name}", ".", "-")
    })
    if contains(keys(local.accounts), split("/", f)[0])
  }

  # Registry entry per model, stored in APIM (named value model-meta-<key>). The model-project-connection stack and
  # every project pipeline read the registry from APIM: it is the single source of truth.
  registry = {
    for name, m in local.models : name => {
      name         = name
      api          = m.api
      status       = m.status
      purpose      = try(m.purpose, "serving") # judge: scores evaluations; onboarding turns Prompt Shields off for it
      profile      = m.profile                 # model type: chooses the evaluation pack
      embedding    = try(m.embedding, null)    # embedding models: {dimensions}; null for chat models
      governance   = m.governance              # governance.yaml: tier, AICOE record, AIIA, people impact, sponsor, intake, lifecycle
      lifecycle    = m.governance.lifecycle.state
      format       = m.model.format
      model        = m.model.name
      version      = m.model.version
      account      = m.account
      region       = local.accounts[m.account].region
      deployment   = m.deployment.name
      capacity_tpm = m.deployment.capacity * 1000
      guardrail    = m.guardrail
      backend_id   = m.backend_id
      kill_switch  = "ks-model-${m.key}"
      # Model card summary for the Developer Portal: the first paragraph of docs.md after its title.
      summary = substr(trimspace(try(split("\n\n", trimspace(replace(file("${local.accounts_dir}/${m.account}/models/${name}/${m.docs_file}"), "/^#[^\n]*\n/", "")))[0], "")), 0, 400)
    }
  }

  # Developer Portal: the model catalog is the description of the API "Model catalog" (its own page; an API
  # description has no length limit, a product description 1,000 characters): a table of every model, then each
  # model's card (its docs.md, headings one level down). The product description stays short and points to it.
  model_cards = {
    for name, m in local.models : name =>
    replace(trimspace(replace(file("${local.accounts_dir}/${m.account}/models/${name}/${m.docs_file}"), "/^#[^\n]*\n/", "")), "/(?m)^#/", "###")
  }
  catalog = join("\n", concat([
    "Models served by the AI gateway. A project reaches them through its own model API (`models/<project>`); its agents use `<connection>/<model>`, where `<connection>` is the project's own connection name (`models.connection` in its `project.yaml`).",
    "",
    "**Request a model:** add it to `models.allowed` in your project's `project.yaml`, with tokens per minute and per day; the platform team approves the pull request. A model that isn't listed here needs approval first: ask the platform team.",
    "",
    "| Model | Status | Region | Content safety | Capacity (TPM) | Use in an agent |",
    "|---|---|---|---|---|---|",
    ], [for n, r in local.registry : "| **${n}**: ${r.summary} | ${r.status} | ${r.region} | ${r.guardrail} | ${r.capacity_tpm} | `<connection>/${n}` |"],
    flatten([for n in sort(keys(local.models)) : ["", "## ${n}", "", local.model_cards[n]]])
  ))
  catalog_api = "model-catalog"
  product_description = join("\n", [
    "Models served by the AI gateway, for agents of onboarded projects. Each project reaches them through its own model API (`models/<project>`).",
    "",
    "**Every model, with its status, region, content safety, capacity and model card: see the API _Model catalog_ in this product.**",
  ])
}
