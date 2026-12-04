#!/usr/bin/env bash
# Optional: lets the gateway (APIM) call Foundry, Content Safety and tool backends with a USER-ASSIGNED identity
# instead of its system-assigned one, so its roles survive APIM being recreated and can be granted before it exists.
# Adds only: one user-assigned identity, attached to APIM next to the system-assigned one (which stays), and the same
# role assignments APIM's system-assigned identity holds. Nothing changes until the GitHub variable
# APIM_IDENTITY_CLIENT_ID is set and gateway-policy-deployment runs; removing the variable switches back.
set -euo pipefail
S=3471ad5a-d8a8-4a80-b30b-668798733c14
RG=az-rg-tst-model-npr-01
APIM=apim-agents-3471ad
UAI=id-apim-agents-3471ad
AGENTS=az-aif-tst-model-npr-01          # agent account (agent calls)
MODELS=aif-tst-models-3471ad            # model-hosting account (model calls)
CS=cs-tst-3471ad                        # Content Safety (gateway prompt checks)

echo "== 1. User-assigned identity $UAI"
az identity show -g $RG -n $UAI --subscription $S -o none 2>/dev/null \
  || az identity create -g $RG -n $UAI -l "$(az apim show -g $RG -n $APIM --subscription $S --query location -o tsv)" \
       --subscription $S -o none
UAI_ID=$(az identity show -g $RG -n $UAI --subscription $S --query id -o tsv)
UAI_PRINCIPAL=$(az identity show -g $RG -n $UAI --subscription $S --query principalId -o tsv)
UAI_CLIENT=$(az identity show -g $RG -n $UAI --subscription $S --query clientId -o tsv)

echo "== 2. Attach it to $APIM (the system-assigned identity stays)"
APIM_ID=$(az apim show -g $RG -n $APIM --subscription $S --query id -o tsv)
if az apim show -g $RG -n $APIM --subscription $S --query "identity.userAssignedIdentities" -o json | grep -qi "$UAI"; then
  echo "   already attached"
else
  az rest --method patch --url "https://management.azure.com$APIM_ID?api-version=2024-05-01" -o none --body "{
    \"identity\": {\"type\": \"SystemAssigned, UserAssigned\", \"userAssignedIdentities\": {\"$UAI_ID\": {}}}}"
  echo "   attached; waiting for APIM to finish updating"
  az apim wait -g $RG -n $APIM --subscription $S --custom "provisioningState=='Succeeded'" --interval 20 --timeout 1800
fi

echo "== 3. The same roles as APIM's system-assigned identity"
grant() {   # <role> <account>
  local scope; scope=$(az cognitiveservices account show -n "$2" -g $RG --subscription $S --query id -o tsv)
  if az role assignment list --assignee "$UAI_PRINCIPAL" --role "$1" --scope "$scope" --query "[0].id" -o tsv | grep -q .; then
    echo "   $1 on $2 (already)"
  else
    az role assignment create --assignee-object-id "$UAI_PRINCIPAL" --assignee-principal-type ServicePrincipal \
      --role "$1" --scope "$scope" -o none
    echo "   $1 on $2"
  fi
}
grant "Foundry User" $MODELS
grant "Foundry User" $AGENTS
grant "Foundry Agent User Identity Impersonation" $AGENTS
grant "Cognitive Services User" $CS

cat <<EOT
done. Role assignments can take a few minutes to apply.
To switch the gateway to this identity (ai-gateway, GitHub environment model-dev), then run gateway-policy-deployment:
  gh variable set APIM_IDENTITY_CLIENT_ID --env model-dev -R DeepuMM/ai-gateway --body $UAI_CLIENT
To switch back to the system-assigned identity: delete the variable and run gateway-policy-deployment again.
Tool owners whose tool uses backend_auth: managed_identity grant their backend's role to this identity too.
EOT
