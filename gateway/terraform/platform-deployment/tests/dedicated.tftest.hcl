# Plan test with mocked providers: a dedicated deployment (models/<model>/deployments/<name>.yaml) becomes a deployment
# of the same model and version with the project's capacity; a model that isn't validated can't have one. Fixture definitions in tests/fixtures/, no Azure access.
variables {
  environment          = "dev"
  apim_subscription_id = "00000000-0000-0000-0000-000000000000"
  apim_resource_group  = "rg"
  apim_name            = "apim"
}

mock_provider "azurerm" {
  mock_data "azurerm_api_management" {
    defaults = {
      id          = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg/providers/Microsoft.ApiManagement/service/apim"
      name        = "apim"
      gateway_url = "https://apim.azure-api.net"
    }
  }
  mock_data "azurerm_cognitive_account" {
    defaults = {
      id       = "/subscriptions/00000000-0000-0000-0000-000000000000/resourceGroups/rg/providers/Microsoft.CognitiveServices/accounts/acct"
      endpoint = "https://acct.cognitiveservices.azure.com/"
    }
  }
}

mock_provider "azapi" {}

run "dedicated_deployment" {
  command = plan

  variables {
    definitions_dir = "tests/fixtures/dedicated-ok"
  }

  assert {
    condition     = azurerm_cognitive_deployment.dedicated["gpt-test-credit"].sku[0].capacity == 200 && azurerm_cognitive_deployment.dedicated["gpt-test-credit"].sku[0].name == "GlobalStandard"
    error_message = "The dedicated deployment should get its own SKU and capacity."
  }
  assert {
    condition     = azurerm_cognitive_deployment.dedicated["gpt-test-credit"].model[0].version == "2026-01-01" && azurerm_cognitive_deployment.dedicated["gpt-test-credit"].version_upgrade_option == "NoAutoUpgrade"
    error_message = "A dedicated deployment serves the model's exact, pinned version."
  }
  assert {
    condition     = azurerm_cognitive_deployment.model["gpt-test"].sku[0].capacity == 50
    error_message = "The model's shared deployment keeps its own capacity."
  }
}

run "refuses_a_model_not_yet_validated" {
  command = plan

  variables {
    definitions_dir = "tests/fixtures/dedicated-onboarded"
  }

  expect_failures = [terraform_data.dedicated_definitions]
}

run "refuses_extra_evaluators_without_a_passed_evaluation" {
  command = plan

  variables {
    definitions_dir = "tests/fixtures/dedicated-ok"
    evals_dir       = "tests/fixtures/evals-extra"
  }

  expect_failures = [terraform_data.dedicated_definitions]
}

run "deploys_once_the_extra_evaluation_passed" {
  command = plan

  variables {
    definitions_dir = "tests/fixtures/dedicated-evaluated"
    evals_dir       = "tests/fixtures/evals-extra"
  }

  assert {
    condition     = azurerm_cognitive_deployment.dedicated["gpt-test-credit"].sku[0].capacity == 200
    error_message = "With the record of its passed extra evaluation, the deployment is created."
  }
}
