variable "environment" {
  description = "Environment name (dev, uat, prd)."
  type        = string
  default     = "dev"
}

# Platform coordinates of the environment: GitHub environment variables (model-<environment>), passed by the workflow
# as TF_VAR_*. Nothing about an environment is kept in this repository.
variable "apim_subscription_id" {
  description = "Subscription of the AI gateway (APIM). GitHub variable APIM_SUBSCRIPTION_ID."
  type        = string
}

variable "apim_resource_group" {
  description = "Resource group of the AI gateway. GitHub variable APIM_RESOURCE_GROUP."
  type        = string
}

variable "apim_name" {
  description = "The AI gateway (APIM instance). GitHub variable APIM_NAME."
  type        = string
}

variable "models_product" {
  description = "APIM product of the model catalog and the projects' model APIs. GitHub variable MODELS_PRODUCT."
  type        = string
  default     = "platform-models"
}

variable "portal_anonymous" {
  description = "Developer Portal: products visible without sign-in. GitHub variable PORTAL_ANONYMOUS."
  type        = bool
  default     = false
}

variable "apim_identity_client_id" {
  description = "Which managed identity APIM uses to read a connected model's key from Key Vault: empty = its system-assigned identity (default); a client ID = that user-assigned identity, attached to APIM. GitHub variable APIM_IDENTITY_CLIENT_ID."
  type        = string
  default     = ""

  validation {
    condition     = var.apim_identity_client_id == "" || can(regex("^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$", var.apim_identity_client_id))
    error_message = "apim_identity_client_id: empty (system-assigned identity) or the client ID (a GUID) of a user-assigned identity attached to APIM."
  }
}

variable "evals_dir" {
  description = "Folder of the evaluation packs; empty = gateway/model-evals in this repository. Tests point it at a fixture."
  type        = string
  default     = ""
}

variable "definitions_dir" {
  description = "Folder of the hosting accounts' model definitions; empty = gateway/foundry-accounts in this repository. Tests point it at a fixture."
  type        = string
  default     = ""
}
