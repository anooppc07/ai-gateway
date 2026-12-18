## Validation: catches a wrong model definition before anything is changed

# Preconditions, not a check block: a check block only warns, so a wrong definition would still be applied.
resource "terraform_data" "model_definitions" {
  lifecycle {
    precondition {
      condition     = alltrue([for n, m in local.models : m.name == n])
      error_message = "model.yaml 'name' must equal its folder name (the gateway model name)."
    }
    precondition {
      condition     = alltrue([for n, m in local.models : can(regex("^[a-z0-9][a-z0-9.-]{0,62}$", n))])
      error_message = "Gateway model names: lowercase letters, digits, dots and hyphens, at most 63 characters."
    }
    precondition {
      condition     = alltrue([for n, m in local.foundry_models : contains(local.accounts[m.account].formats, m.model.format)])
      error_message = "A model's format must be one of its hosting account's formats (account.yaml)."
    }
    precondition {
      condition     = alltrue([for n, m in local.models : contains(["openai", "embeddings", "score"], m.api) && contains(["active", "deprecated"], m.status)])
      error_message = "api must be 'openai' (chat models), 'embeddings' (embedding models) or 'score' (classic ML, connected); status must be 'active' or 'deprecated'."
    }
    precondition {
      # The model type and the gateway API go together: an embedding model is called on /embeddings, a classic ML
      # model (classification) on /score, every other model on /chat/completions. An embedding model records the
      # vector size it returns; a classic ML model is always a connected one.
      condition = alltrue([for n, m in local.models : (
        try(m.profile, "") == "embedding"
        ? m.api == "embeddings" && try(tonumber(m.embedding.dimensions), 0) > 0
        : try(m.profile, "") == "classification" ? m.api == "score" && try(m.connected, null) != null
        : m.api == "openai"
      )])
      error_message = "An embedding model (profile: embedding) needs api: embeddings and embedding.dimensions; a classic ML model (classification) api: score on a connected endpoint; any other model api: openai: ${join(", ", [for n, m in local.models : n if !(try(m.profile, "") == "embedding" ? m.api == "embeddings" : try(m.profile, "") == "classification" ? m.api == "score" : m.api == "openai")])}."
    }
    precondition {
      # A connected model: an https endpoint of a known provider, a versioned provider model, and how the gateway
      # authenticates: managed identity (Azure Databricks) or a key held in Key Vault (a secret URI, never the key).
      condition = alltrue([for n, m in local.connected_models : (
        contains(["databricks", "gemini", "openai-compatible", "azureml"], try(m.connected.provider, "")) &&
        startswith(try(m.connected.endpoint, ""), "https://") &&
        # LLMs: OpenAI-compatible. Classic ML (api score): an MLflow model on Azure ML (pinned azureml:<name>:<version>,
        # checked against the endpoint by the evaluation) or Databricks.
        (try(m.api, "openai") == "score" ? (
          try(m.model.format, "") == "MLflow" && contains(["azureml", "databricks"], m.connected.provider) &&
          (m.connected.provider != "azureml" || (can(regex("^azureml:[^:]+:[0-9]+$", try(m.connected.served_model, ""))) &&
          can(regex("/onlineEndpoints/", try(m.connected.resource_id, "")))))
        ) : try(m.model.format, "") == "OpenAI-compatible") &&
        !endswith(lower(try(m.model.name, "latest")), "latest") &&
        try(tonumber(m.connected.capacity), 0) > 0 && (
          (try(m.connected.auth.type, "") == "managed-identity" && contains(["databricks", "azureml"], m.connected.provider)) ||
          (try(m.connected.auth.type, "") == "key-vault" && can(regex("^https://[a-z0-9-]+\\.vault\\.azure\\.net/secrets/", try(m.connected.auth.secret, ""))))
        )
      )])
      error_message = "A connected model needs connected.provider (databricks, gemini, openai-compatible, azureml), an https connected.endpoint, model.format OpenAI-compatible (LLMs) or MLflow (classic ML, api score, with connected.served_model azureml:<name>:<version> and connected.resource_id on Azure ML), a versioned model.name, connected.capacity, and connected.auth: managed-identity (Azure Databricks, Azure ML) or key-vault with a Key Vault secret URI: ${join(", ", keys(local.connected_models))}."
    }
    precondition {
      condition     = alltrue([for n, m in local.models : contains(["serving", "judge"], try(m.purpose, "serving"))])
      error_message = "purpose must be 'serving' (default) or 'judge' (scores evaluations only)."
    }
    # Phase 1 governance metadata, from the intake request: no model is onboarded without it.
    precondition {
      condition     = alltrue([for n, m in local.models : contains(["general-purpose", "reasoning", "embedding", "classification"], try(m.profile, ""))])
      error_message = "profile is required in model.yaml: general-purpose, reasoning, embedding or classification (from the intake request)."
    }
    precondition {
      condition = alltrue([for n, m in local.models : (
        contains([1, 2, 3, 4], try(m.governance.tier, 0)) && try(m.governance.tier_record, "") != "" && try(m.governance.aiia, "") != ""
      )])
      error_message = "governance.yaml is required next to model.yaml, with tier (1-4; tier 0 is prohibited), tier_record and aiia (from the intake request)."
    }
    # Lifecycle state, in governance.yaml: each change is a merged, reviewed pull request; the registry shows it.
    precondition {
      condition     = alltrue([for n, m in local.models : contains(["onboarded", "evaluated", "validated", "retiring", "retired"], try(m.governance.lifecycle.state, ""))])
      error_message = "governance.yaml lifecycle.state is required: onboarded, evaluated, validated, retiring or retired."
    }
    # Retirement: a notice goes out only with an approved alternative. The replacement must be validated, as the
    # replacement of this model, by a platform evaluation run against the version of this model deployed now.
    precondition {
      condition = alltrue([for n, m in local.models : (
        !contains(["retiring", "retired"], m.governance.lifecycle.state) || (
          can(regex("^\\d{4}-\\d{2}-\\d{2}$", try(m.governance.lifecycle.retirement.date, ""))) &&
          try(local.models[m.governance.lifecycle.retirement.replacement].governance.lifecycle.state, "") == "validated" &&
          try(local.models[m.governance.lifecycle.retirement.replacement].governance.lifecycle.replaces, "") == n &&
          try(local.models[m.governance.lifecycle.retirement.replacement].governance.lifecycle.evaluation.baseline_version, "") == m.model.version
        )
      )])
      error_message = "A retiring or retired model needs lifecycle.retirement.date (YYYY-MM-DD) and a replacement that is validated, replaces it, and was evaluated against its current version (evaluation.baseline_version): ${join("; ", [for n, m in local.models : "${n} -> ${try(m.governance.lifecycle.retirement.replacement, "?")}" if contains(["retiring", "retired"], m.governance.lifecycle.state)])}."
    }
    # A model is retired only on or after its date (an earlier retirement first brings the date forward in a
    # reviewed pull request). A notice's future date is checked when it's given (retirement.py), not here: once the
    # date passes, deploys must keep working until the retirement pull request is merged.
    precondition {
      condition = alltrue([for n, m in local.models : (
        m.governance.lifecycle.state != "retired" || timecmp("${try(m.governance.lifecycle.retirement.date, "2999-01-01")}T00:00:00Z", plantimestamp()) <= 0
      )])
      error_message = "A model can be retired only on or after its retirement date."
    }
    precondition {
      condition     = alltrue([for n, m in local.models : !m.governance_inline])
      error_message = "Governance fields belong in governance.yaml (owned by model risk), not in model.yaml."
    }
    # Pinned versions: Azure must never swap the version that was evaluated and approved. A new version is
    # onboarded as its own model folder and evaluated before any project uses it.
    precondition {
      # A connected model has no deployment here: its version is pinned on its endpoint (connected.served_model, checked
      # before each evaluation) or by its versioned provider model ID.
      condition     = alltrue([for n, m in local.foundry_models : try(m.deployment.version_upgrade, "") == "NoAutoUpgrade"])
      error_message = "deployment.version_upgrade must be NoAutoUpgrade: model versions are pinned and changed only through onboarding."
    }
    precondition {
      condition     = alltrue([for n, m in local.models : can(regex("^[0-9A-Za-z.-]+$", tostring(m.model.version)))])
      error_message = "model.version must be an explicit version (for example \"2025-08-07\"), not empty."
    }
  }
}

# Dedicated deployments (models/<model>/deployments/<name>.yaml): one project's own capacity of a validated model.
resource "terraform_data" "dedicated_definitions" {
  lifecycle {
    precondition {
      condition     = length(local.dedicated_misplaced) == 0
      error_message = "A connected model has no deployment in the hosting account, so it can't have dedicated deployments: ${join(", ", local.dedicated_misplaced)}."
    }
    precondition {
      condition     = length(local.dedicated) == length(local.dedicated_files)
      error_message = "Dedicated deployment names must be unique across all models."
    }
    precondition {
      condition = alltrue([for n, d in local.dedicated : (
        try(d.name, "") == n && can(regex("^[a-z0-9][a-z0-9.-]{0,62}$", n))
      )])
      error_message = "A dedicated deployment's 'name' must equal its file name (<name>.yaml): lowercase letters, digits, dots and hyphens, at most 63 characters."
    }
    precondition {
      # Foundry deployment names are unique in a hosting account, and a gateway model name can't be reused.
      condition = alltrue([for n, d in local.dedicated : (
        !contains(keys(local.models), n) &&
        !contains([for mn, m in local.foundry_models : m.deployment.name if m.account == d.account], n)
      )])
      error_message = "A dedicated deployment can't take the name of a model or of another deployment in its hosting account: ${join(", ", [for n, d in local.dedicated : n if contains(keys(local.models), n) || contains([for mn, m in local.foundry_models : m.deployment.name if m.account == d.account], n)])}."
    }
    precondition {
      condition     = alltrue([for n, d in local.dedicated : can(regex("^[a-z0-9][a-z0-9-]{0,62}$", try(d.project, "")))])
      error_message = "A dedicated deployment needs 'project': the owning project's name (lowercase letters, digits, hyphens)."
    }
    precondition {
      condition     = alltrue([for n, d in local.dedicated : contains(local.dedicated_skus, try(d.sku, "")) && try(floor(tonumber(d.capacity)) == tonumber(d.capacity) && tonumber(d.capacity) > 0, false)])
      error_message = "A dedicated deployment needs 'sku' (${join(", ", local.dedicated_skus)}) and 'capacity' in thousands of tokens per minute (a whole number above 0)."
    }
    precondition {
      # A project gets its own capacity of a model only once the model is validated; existing ones stay while the
      # model is retiring. Retired: remove the deployment files in the retirement pull request.
      condition     = alltrue([for n, d in local.dedicated : contains(["validated", "retiring"], local.models[d.model].governance.lifecycle.state)])
      error_message = "Dedicated deployments only for validated (or retiring) models: ${join(", ", [for n, d in local.dedicated : "${n} (${d.model}: ${local.models[d.model].governance.lifecycle.state})" if !contains(["validated", "retiring"], local.models[d.model].governance.lifecycle.state)])}."
    }
  }
}

## Model deployment in its hosting Foundry account

resource "azurerm_cognitive_deployment" "model" {
  for_each = local.foundry_models

  name                   = each.value.deployment.name
  cognitive_account_id   = data.azurerm_cognitive_account.hosting[each.value.account].id
  rai_policy_name        = each.value.guardrail
  version_upgrade_option = each.value.deployment.version_upgrade

  model {
    format  = each.value.model.format
    name    = each.value.model.name
    version = each.value.model.version
  }

  sku {
    name     = each.value.deployment.sku
    capacity = each.value.deployment.capacity
  }
}

# Deployments that existed before this pipeline are adopted, not recreated (deployment.existing: true).
import {
  for_each = { for n, m in local.foundry_models : n => m if try(m.deployment.existing, false) }
  to       = azurerm_cognitive_deployment.model[each.key]
  id       = "${data.azurerm_cognitive_account.hosting[each.value.account].id}/deployments/${each.value.deployment.name}"
}

## Gateway backend: the hosting account's Azure OpenAI endpoint. APIM authenticates with its managed identity
## (policy in the model-project-connection stack); its identity needs Foundry User on the hosting account.

resource "azurerm_api_management_backend" "model" {
  for_each = local.foundry_models

  name                = each.value.backend_id
  api_management_name = data.azurerm_api_management.this.name
  resource_group_name = data.azurerm_api_management.this.resource_group_name
  protocol            = "http"
  url                 = "${trimsuffix(data.azurerm_cognitive_account.hosting[each.value.account].endpoint, "/")}/openai"
  description         = "Model ${each.key}: deployment ${each.value.deployment.name} in ${each.value.account}"

  depends_on = [azurerm_cognitive_deployment.model]
}

## Dedicated deployments: the same model and version as the model's shared deployment, pinned the same way, with the
## model's guardrail, and the owning project's capacity. Their own backend (the hosting account's endpoint).

resource "azurerm_cognitive_deployment" "dedicated" {
  for_each = local.dedicated

  name                   = each.key
  cognitive_account_id   = data.azurerm_cognitive_account.hosting[each.value.account].id
  rai_policy_name        = local.models[each.value.model].guardrail
  version_upgrade_option = local.models[each.value.model].deployment.version_upgrade

  model {
    format  = local.models[each.value.model].model.format
    name    = local.models[each.value.model].model.name
    version = local.models[each.value.model].model.version
  }

  sku {
    name     = each.value.sku
    capacity = each.value.capacity
  }

  depends_on = [terraform_data.dedicated_definitions]
}

resource "azurerm_api_management_backend" "dedicated" {
  for_each = local.dedicated

  name                = each.value.backend_id
  api_management_name = data.azurerm_api_management.this.name
  resource_group_name = data.azurerm_api_management.this.resource_group_name
  protocol            = "http"
  url                 = "${trimsuffix(data.azurerm_cognitive_account.hosting[each.value.account].endpoint, "/")}/openai"
  description         = "Dedicated deployment ${each.key} of model ${each.value.model} for project ${each.value.project}, in ${each.value.account}"

  depends_on = [azurerm_cognitive_deployment.dedicated]
}

resource "azurerm_api_management_named_value" "dedicated_registry" {
  for_each = local.dedicated_registry

  name                = "deploy-meta-${local.dedicated[each.key].key}"
  display_name        = "deploy-meta-${local.dedicated[each.key].key}"
  api_management_name = data.azurerm_api_management.this.name
  resource_group_name = data.azurerm_api_management.this.resource_group_name
  value               = jsonencode(each.value)
  secret              = false
  tags                = ["model-registry", "dedicated"]

  depends_on = [azurerm_api_management_backend.dedicated]
}

# Per deployment, under the model's own kill switch (which stops all of the model's deployments).
resource "azurerm_api_management_named_value" "dedicated_kill_switch" {
  for_each = local.dedicated

  name                = "ks-deploy-${each.value.key}"
  display_name        = "ks-deploy-${each.value.key}"
  api_management_name = data.azurerm_api_management.this.name
  resource_group_name = data.azurerm_api_management.this.resource_group_name
  value               = "active"
  secret              = false
  tags                = ["kill-switch", "deployment"]

  lifecycle {
    # After creation the value belongs to operations, as for the model's kill switch.
    ignore_changes = [value]
  }
}

## Connected models: an external OpenAI-compatible endpoint (Azure Databricks Model Serving, Google Gemini, other).
## Azure Databricks: the route fragment authenticates with APIM's managed identity (Entra token for Azure Databricks),
## which must be a service principal in the workspace with Can Query on the serving endpoint. A key held in Key Vault:
## a secret named value read with APIM's identity (Key Vault Secrets User on the vault), sent by the backend as
## "Authorization: Bearer <key>". The key is never in Git or in the registry.

resource "azurerm_api_management_named_value" "connected_key" {
  for_each = local.connected_keys

  name                = "model-key-${each.value.key}"
  display_name        = "model-key-${each.value.key}"
  api_management_name = data.azurerm_api_management.this.name
  resource_group_name = data.azurerm_api_management.this.resource_group_name
  secret              = true
  tags                = ["model-key", "connected"]

  value_from_key_vault {
    secret_id          = each.value.connected.auth.secret
    identity_client_id = var.apim_identity_client_id == "" ? null : var.apim_identity_client_id
  }
}

resource "azurerm_api_management_backend" "connected" {
  for_each = local.connected_models

  name                = each.value.backend_id
  api_management_name = data.azurerm_api_management.this.name
  resource_group_name = data.azurerm_api_management.this.resource_group_name
  protocol            = "http"
  url                 = trimsuffix(trimsuffix(each.value.connected.endpoint, "/"), each.value.connected.provider == "azureml" ? "/score" : "")
  description         = "Connected model ${each.key}: ${each.value.connected.provider} endpoint, provider model ${each.value.model.name}"

  dynamic "credentials" {
    for_each = contains(keys(local.connected_keys), each.key) ? [1] : []
    content {
      header = { Authorization = "Bearer {{model-key-${each.value.key}}}" }
    }
  }

  depends_on = [azurerm_api_management_named_value.connected_key]
}

## Registry entry (read by model-project-connection and project pipelines) and kill switch per model

resource "azurerm_api_management_named_value" "registry" {
  for_each = local.registry

  name                = "model-meta-${local.models[each.key].key}"
  display_name        = "model-meta-${local.models[each.key].key}"
  api_management_name = data.azurerm_api_management.this.name
  resource_group_name = data.azurerm_api_management.this.resource_group_name
  value               = jsonencode(each.value)
  secret              = false
  tags                = ["model-registry"]

  depends_on = [azurerm_api_management_backend.model, azurerm_api_management_backend.connected]
}

resource "azurerm_api_management_named_value" "kill_switch" {
  for_each = local.models

  name                = "ks-model-${each.value.key}"
  display_name        = "ks-model-${each.value.key}"
  api_management_name = data.azurerm_api_management.this.name
  resource_group_name = data.azurerm_api_management.this.resource_group_name
  value               = "active"
  secret              = false
  tags                = ["kill-switch", "model"]

  lifecycle {
    # After creation the value belongs to operations (APIM > Named values, or the kill-switch workflow),
    # so an apply never re-activates a suspended model.
    ignore_changes = [value]
  }
}

## Product: every project's model API is added to it (model-project-connection stack)

resource "azurerm_api_management_product" "models" {
  product_id            = local.env.gateway.models_product
  display_name          = "Platform models"
  description           = local.product_description # at most 1,000 characters (APIM); the catalog is the API below
  api_management_name   = data.azurerm_api_management.this.name
  resource_group_name   = data.azurerm_api_management.this.resource_group_name
  subscription_required = true
  approval_required     = true
  subscriptions_limit   = 100 # required with approval_required
  published             = true

  lifecycle {
    precondition {
      condition     = length(local.product_description) <= 1000
      error_message = "The product description is ${length(local.product_description)} characters; APIM allows at most 1,000. The catalog itself belongs in the Model catalog API (no length limit)."
    }
  }
}

# Signed-in developers see the product (and its catalog) in the Developer Portal.
resource "azurerm_api_management_product_group" "developers" {
  product_id          = azurerm_api_management_product.models.product_id
  group_name          = "developers"
  api_management_name = data.azurerm_api_management.this.name
  resource_group_name = data.azurerm_api_management.this.resource_group_name
}

# Without portal sign-in (GitHub variable PORTAL_ANONYMOUS: true), anonymous visitors see the catalog too.
resource "azurerm_api_management_product_group" "guests" {
  count               = try(local.env.gateway.portal_anonymous, false) ? 1 : 0
  product_id          = azurerm_api_management_product.models.product_id
  group_name          = "guests"
  api_management_name = data.azurerm_api_management.this.name
  resource_group_name = data.azurerm_api_management.this.resource_group_name
}

# Platform evaluation project, one per hosting account: the platform team's own Foundry project, where the
# model-evaluation workflow evaluates a candidate model against the model it would replace. It sits in the account
# that hosts the models, so it reaches every deployment there directly (no connection, no project, nothing per
# model). Use cases never call it. Its managed identity needs Cognitive Services OpenAI User on the account, granted
# once (README, Platform evaluation).
resource "azapi_resource" "eval_project" {
  for_each = local.accounts

  type      = "Microsoft.CognitiveServices/accounts/projects@2025-06-01"
  name      = "platform-eval"
  parent_id = data.azurerm_cognitive_account.hosting[each.key].id
  location  = data.azurerm_cognitive_account.hosting[each.key].location

  identity {
    type = "SystemAssigned"
  }

  body = {
    properties = {
      displayName = "Platform model evaluation"
      description = "AI platform team: candidate models against the models they would replace. Not for use cases."
    }
  }
}

# A retired model is blocked at the gateway for every project: its kill switch is held at "retired" (the route
# fragment answers 410 with the replacement's name in the registry). Unlike an operator's suspension, this comes
# from Git: an apply sets it again, so a retired model is reactivated only by un-retiring it in a pull request.
resource "azapi_update_resource" "retired" {
  for_each = { for n, m in local.models : n => m if m.governance.lifecycle.state == "retired" }

  type        = "Microsoft.ApiManagement/service/namedValues@2024-05-01"
  resource_id = azurerm_api_management_named_value.kill_switch[each.key].id
  body = {
    properties = {
      value = "retired"
    }
  }
}

## Model catalog page in the Developer Portal: an API with no operations (nothing to call), whose description is the
## catalog. An API description has no length limit, so the catalog grows with the models.

resource "azurerm_api_management_api" "catalog" {
  name                  = local.catalog_api
  display_name          = "Model catalog"
  description           = local.catalog
  path                  = "catalog/models"
  protocols             = ["https"]
  revision              = "1"
  subscription_required = true
  api_management_name   = data.azurerm_api_management.this.name
  resource_group_name   = data.azurerm_api_management.this.resource_group_name
}

resource "azurerm_api_management_product_api" "catalog" {
  product_id          = azurerm_api_management_product.models.product_id
  api_name            = azurerm_api_management_api.catalog.name
  api_management_name = data.azurerm_api_management.this.name
  resource_group_name = data.azurerm_api_management.this.resource_group_name
}
