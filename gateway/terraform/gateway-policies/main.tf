## Shared gateway policy fragments, included by every project API, agent operation and project model API policy.
## A change here reaches all of them on this APIM at once, without redeploying any agent or project.

# The environment's Entra tenant, for the token check in the model-api-caller fragment.
resource "azurerm_api_management_named_value" "tenant_id" {
  name                = "gateway-tenant-id"
  display_name        = "gateway-tenant-id"
  api_management_name = data.azurerm_api_management.this.name
  resource_group_name = data.azurerm_api_management.this.resource_group_name
  value               = local.env.tenant_id
  secret              = false
  tags                = ["policy-fragments"]
}

# The gateway's agent app (Entra), for the token and role check in the agent-caller fragment: its client ID is the
# audience of callers' tokens. Created once per environment by scripts/setup_agents_app.py (a tenant admin). Until it
# exists the value is "not-configured": agent-caller then takes Foundry tokens only (no token is ever issued for that
# audience), tool-caller takes the calling project's identity, and onboarding connects tools with it.
resource "azurerm_api_management_named_value" "agents_app_id" {
  name                = "agents-app-id"
  display_name        = "agents-app-id"
  api_management_name = data.azurerm_api_management.this.name
  resource_group_name = data.azurerm_api_management.this.resource_group_name
  value               = var.agents_app_id != "" ? var.agents_app_id : "not-configured"
  secret              = false
  tags                = ["policy-fragments"]
}

# Which managed identity APIM uses for its own calls (Foundry, Content Safety, tool backends): "systemAssigned" = its
# system-assigned identity; otherwise the client ID of a user-assigned identity attached to APIM. Read by the
# fragments model-api-route and project-inbound, and by the tool policies (agent-deployment tool-deploy).
resource "azurerm_api_management_named_value" "apim_identity" {
  name                = "apim-identity-client-id"
  display_name        = "apim-identity-client-id"
  api_management_name = data.azurerm_api_management.this.name
  resource_group_name = data.azurerm_api_management.this.resource_group_name
  value               = local.apim_identity_client_id
  secret              = false
  tags                = ["policy-fragments"]
}

# Azure AI Language endpoint for the agent-pii fragment (PII detection, APIM managed identity), without a trailing
# slash; "none" when the environment has no Language account (APIM needs a value; the fragment then skips the call).
resource "azurerm_api_management_named_value" "pii_language_endpoint" {
  name                = "pii-language-endpoint"
  display_name        = "pii-language-endpoint"
  api_management_name = data.azurerm_api_management.this.name
  resource_group_name = data.azurerm_api_management.this.resource_group_name
  value               = local.language_set ? trimsuffix(data.azurerm_cognitive_account.language[0].endpoint, "/") : "none"
  secret              = false
  tags                = ["policy-fragments"]
}

# Global kill switch, checked by agent-guardrails and model-api-route: anything other than "active" stops every
# agent and model API on this gateway. Created "active"; after that the value belongs to operations (APIM > Named
# values), so an apply never re-activates a suspended gateway.
resource "azurerm_api_management_named_value" "kill_switch_all" {
  name                = "ks-gateway-all"
  display_name        = "ks-gateway-all"
  api_management_name = data.azurerm_api_management.this.name
  resource_group_name = data.azurerm_api_management.this.resource_group_name
  value               = "active"
  secret              = false
  tags                = ["kill-switch", "policy-fragments"]

  lifecycle {
    ignore_changes = [value]
  }
}

# Backend for the model-content-safety fragment (llm-content-safety backend-id="content-safety"). APIM calls Content
# Safety with its managed identity: no keys (the account has local auth off).
resource "azapi_resource" "content_safety_backend" {
  type      = "Microsoft.ApiManagement/service/backends@2024-05-01"
  name      = "content-safety"
  parent_id = data.azurerm_api_management.this.id
  # azapi's embedded schema lacks credentials.managedIdentity for backends, although APIM accepts and stores it
  # (checked on the sandbox with this API version). Validation is off for this resource only.
  schema_validation_enabled = false
  body = {
    properties = {
      url         = data.azurerm_cognitive_account.content_safety.endpoint
      protocol    = "http"
      description = "Azure AI Content Safety ${data.azurerm_cognitive_account.content_safety.name}, for the model-content-safety policy fragment"
      # Same identity as the policies: clientId of a user-assigned identity, or null for the system-assigned one.
      # Always set (null, not left out): azapi ignores properties missing from the body, so leaving clientId out
      # would keep a user-assigned identity after switching back.
      credentials = { managedIdentity = {
        resource = "https://cognitiveservices.azure.com"
        clientId = var.apim_identity_client_id != "" ? var.apim_identity_client_id : null
      } }
    }
  }

}

resource "azurerm_api_management_policy_fragment" "shared" {
  for_each = local.policy_fragments

  api_management_id = data.azurerm_api_management.this.id
  name              = each.key
  format            = "rawxml" # stored as written: no re-serialisation, so no plan drift
  value             = each.value
  description       = "Shared AI gateway policy, managed in gateway/policy-fragments/${each.key}.xml"

  # Preconditions, not a check block: a missing or malformed fragment must stop the apply, not just warn.
  lifecycle {
    precondition {
      condition     = can(regex("^[A-Za-z0-9-]{1,80}$", each.key))
      error_message = "Policy fragment file names (gateway/policy-fragments/<id>.xml): letters, digits and hyphens, at most 80."
    }
    precondition {
      condition     = startswith(trimspace(each.value), "<fragment>")
      error_message = "Policy fragment ${each.key}: the root element must be <fragment>."
    }
  }

  # Fragments reference named values ({{...}}): APIM refuses to save one whose named value doesn't exist yet.
  # Fragments also reference backends (llm-content-safety backend-id): APIM refuses a fragment whose backend is missing.
  depends_on = [azurerm_api_management_named_value.tenant_id, azurerm_api_management_named_value.agents_app_id, azurerm_api_management_named_value.kill_switch_all, azurerm_api_management_named_value.apim_identity, azurerm_api_management_named_value.pii_language_endpoint, azapi_resource.content_safety_backend]
}

# The all-APIs (global) policy: the forward every API's <base /> reaches, streaming for APIs that ask for it
# (stream-response). gateway/policy-global/all-apis.xml.
resource "azurerm_api_management_policy" "all_apis" {
  api_management_id = data.azurerm_api_management.this.id
  xml_content       = file("${local.repo_root}/gateway/policy-global/all-apis.xml")

  lifecycle {
    precondition {
      condition     = strcontains(file("${local.repo_root}/gateway/policy-global/all-apis.xml"), "buffer-response=\"false\"")
      error_message = "gateway/policy-global/all-apis.xml must keep the streaming forward (buffer-response=\"false\") for APIs that set stream-response."
    }
  }
}
