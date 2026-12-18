locals {
  repo_root    = "${path.module}/../../.."
  accounts_dir = var.definitions_dir != "" ? var.definitions_dir : "${local.repo_root}/gateway/foundry-accounts"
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
      key = replace(basename(dirname(f)), ".", "-")
      # A connected model (model.yaml connected: an external OpenAI-compatible endpoint) has no deployment in the
      # hosting account: its backend is named after the model.
      backend_id = replace(
        try(yamldecode(file("${local.accounts_dir}/${f}")).connected, null) != null
        ? "model-connected-${basename(dirname(f))}"
        : "model-${split("/", f)[0]}-${try(yamldecode(file("${local.accounts_dir}/${f}")).deployment.name, "")}",
      ".", "-")
    })
    if contains(keys(local.accounts), split("/", f)[0])
  }

  # Foundry-hosted models (a deployment in the hosting account) and connected models (an external endpoint).
  foundry_models   = { for n, m in local.models : n => m if try(m.connected, null) == null }
  connected_models = { for n, m in local.models : n => m if try(m.connected, null) != null }
  # Connected models whose key is held in Key Vault: one secret named value each, read by APIM's identity.
  connected_keys = { for n, m in local.connected_models : n => m if try(m.connected.auth.type, "") == "key-vault" }

  # Dedicated deployments: more deployments of a Foundry-hosted model, each owned by one project, with its own
  # capacity (models/<model>/deployments/<name>.yaml). Same model and version as the model's shared deployment, so
  # they inherit its validation: no evaluation of their own; the AI platform approves the capacity. Keyed by
  # deployment name, unique in the hosting account and on the gateway.
  dedicated_files = flatten([
    for n, m in local.foundry_models : [
      for f in fileset("${local.accounts_dir}/${m.account}/models/${n}/deployments", "*.yaml") : {
        file  = f
        model = n
        def   = yamldecode(file("${local.accounts_dir}/${m.account}/models/${n}/deployments/${f}"))
      }
    ]
  ])
  dedicated = {
    for d in local.dedicated_files : trimsuffix(d.file, ".yaml") => merge(d.def, {
      file       = d.file
      model      = d.model
      account    = local.models[d.model].account
      key        = replace(trimsuffix(d.file, ".yaml"), ".", "-")
      backend_id = replace("model-${local.models[d.model].account}-${trimsuffix(d.file, ".yaml")}", ".", "-")
    })
  }
  # Deployment definitions under a connected model: refused (a connected model has no deployment here).
  dedicated_misplaced = flatten([
    for n, m in local.connected_models : [
      for f in fileset("${local.accounts_dir}/${m.account}/models/${n}/deployments", "*.yaml") : "${n}/${f}"
    ]
  ])
  # SKUs with capacity in tokens per minute (provisioned throughput comes later).
  dedicated_skus = ["Standard", "GlobalStandard", "DataZoneStandard"]

  # Registry entry per dedicated deployment, in APIM (named value deploy-meta-<key>): which project owns it, and its
  # capacity. Project pipelines read it to route a project's calls to its dedicated deployment.
  dedicated_registry = {
    for name, d in local.dedicated : name => {
      name              = name
      model             = d.model
      project           = try(d.project, "")
      account           = d.account
      region            = local.accounts[d.account].region
      sku               = try(d.sku, "")
      capacity_tpm      = try(d.capacity, 0) * 1000
      lifecycle         = local.models[d.model].governance.lifecycle.state # the model's: dedicated deployments follow it
      backend_id        = d.backend_id
      kill_switch       = "ks-deploy-${d.key}"
      model_kill_switch = "ks-model-${local.models[d.model].key}"
    }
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
      deployment   = try(m.deployment.name, null) # null for a connected model
      capacity_tpm = try(m.connected.capacity, m.deployment.capacity) * 1000
      # A classic ML model (api score) has no tokens: its capacity is calls per minute, in thousands like TPM
      # (connected.capacity 1 = 1,000 calls per minute). Projects' calls_per_minute share it.
      capacity_cpm = m.api == "score" ? try(m.connected.capacity, 0) * 1000 : null
      guardrail    = try(m.guardrail, "provider's own (connected model); answers checked by Content Safety")
      # Connected model: where the gateway sends calls and how it authenticates (never the key itself). Projects'
      # routing tables read provider_model and auth.
      connected = try({
        provider       = m.connected.provider
        endpoint       = m.connected.endpoint
        provider_model = m.model.name
        auth           = m.connected.auth.type
        check_answers  = try(m.connected.check_answers, true)
      }, null)
      backend_id  = m.backend_id
      kill_switch = "ks-model-${m.key}"
      # Dedicated deployments of this model: name -> owning project (details in deploy-meta-<deployment>).
      dedicated = { for dn, d in local.dedicated : dn => try(d.project, "") if d.model == name }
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
    length(local.dedicated) == 0 ? [] : concat(["", "**Dedicated deployments** (capacity reserved for one project):", "", "| Deployment | Model | Project | Capacity (TPM) |", "|---|---|---|---|"],
    [for dn in sort(keys(local.dedicated)) : "| ${dn} | ${local.dedicated[dn].model} | ${try(local.dedicated[dn].project, "")} | ${try(local.dedicated[dn].capacity, 0) * 1000} |"]),
    flatten([for n in sort(keys(local.models)) : ["", "## ${n}", "", local.model_cards[n]]])
  ))
  catalog_api = "model-catalog"
  product_description = join("\n", [
    "Models served by the AI gateway, for agents of onboarded projects. Each project reaches them through its own model API (`models/<project>`).",
    "",
    "**Every model, with its status, region, content safety, capacity and model card: see the API _Model catalog_ in this product.**",
  ])
}
