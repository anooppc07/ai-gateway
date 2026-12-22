#!/usr/bin/env bash
# Optional: Azure AI Language for the gateway's PII check (fragment agent-pii), in Southeast Asia so the text it checks
# stays in the region. Adds only: one Language account (key auth off), Cognitive Services User on it for APIM's
# identities, and the GitHub variables LANGUAGE_ACCOUNT / LANGUAGE_RESOURCE_GROUP of model-dev. Nothing changes for
# agents until gateway-policy-deployment runs (named value pii-language-endpoint) and an agent sets pii in agent.yaml.
# Safe to re-run.
set -euo pipefail
S=3471ad5a-d8a8-4a80-b30b-668798733c14
RG=az-rg-tst-model-npr-01
APIM=apim-agents-3471ad
UAI=id-apim-agents-3471ad                # APIM's user-assigned identity (script 4), if it exists
LANG_ACCOUNT=lang-dev-3471ad
LOCATION=southeastasia
SKU=S                                    # 1,000 requests per minute per feature (S0: 300)

echo "== 1. Language account $LANG_ACCOUNT ($LOCATION, $SKU)"
az cognitiveservices account show -n $LANG_ACCOUNT -g $RG --subscription $S -o none 2>/dev/null \
  || az cognitiveservices account create -n $LANG_ACCOUNT -g $RG --kind TextAnalytics --sku $SKU -l $LOCATION \
       --custom-domain $LANG_ACCOUNT --subscription $S --yes -o none
LANG_ID=$(az cognitiveservices account show -n $LANG_ACCOUNT -g $RG --subscription $S --query id -o tsv)

echo "== 2. Key auth off (APIM calls it with a managed identity)"
az resource update --ids "$LANG_ID" --set properties.disableLocalAuth=true -o none

grant() {   # <principal object id> <label>
  if az role assignment list --assignee "$1" --role "Cognitive Services User" --scope "$LANG_ID" --query "[0].id" -o tsv | grep -q .; then
    echo "   Cognitive Services User for $2 (already)"
  else
    az role assignment create --assignee-object-id "$1" --assignee-principal-type ServicePrincipal \
      --role "Cognitive Services User" --scope "$LANG_ID" -o none
    echo "   Cognitive Services User for $2"
  fi
}
echo "== 3. APIM's identities: Cognitive Services User on $LANG_ACCOUNT"
grant "$(az apim show -g $RG -n $APIM --subscription $S --query identity.principalId -o tsv)" "$APIM (system-assigned)"
UAI_PRINCIPAL=$(az identity show -g $RG -n $UAI --subscription $S --query principalId -o tsv 2>/dev/null || true)
[ -n "$UAI_PRINCIPAL" ] && grant "$UAI_PRINCIPAL" "$UAI (user-assigned)"

echo "== 4. GitHub variables (ai-gateway, model-dev)"
gh variable set LANGUAGE_ACCOUNT        -R DeepuMM/ai-gateway --env model-dev -b $LANG_ACCOUNT
gh variable set LANGUAGE_RESOURCE_GROUP -R DeepuMM/ai-gateway --env model-dev -b $RG

cat <<EOT
done. Role assignments can take a few minutes to apply.
Then run gateway-policy-deployment for dev: named value pii-language-endpoint = $(az cognitiveservices account show -n $LANG_ACCOUNT -g $RG --subscription $S --query properties.endpoint -o tsv)
EOT
