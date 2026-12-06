#!/usr/bin/env bash
# Test bed only: the "team" side of the classic ML proof of concept, in the sandbox. Run once by someone who can
# create resources and assign roles in rg-ai-gateway-sandbox (Owner), in Azure Cloud Shell (bash):
#
#   bash 5-classic-ml-team.sh
#
# It plays two roles that a real client has separately:
#   the model team     an Azure ML workspace with two income classifiers (v1 in production, v2 to replace it) as
#                      MLflow models on two managed online endpoints that accept Microsoft Entra tokens only
#   the data owner     a storage account with the hold-out file, shared read-only with the platform's pipeline
# and grants the platform what it needs (the platform can't assign roles itself):
#   APIM's managed identity      score permission on the team's endpoints (the gateway calls them)
#   the pipeline identity        score permission (the evaluation calls them) and Storage Blob Data Reader on the
#                                hold-out container (it reads the data, can't change it)
# At the end it prints the values to put on the two onboarding requests.
#
# Cost: two small endpoint instances (Standard_DS2_v2 or the next size with quota) while they exist (delete with the commands printed at the end).
set -euo pipefail
S=3471ad5a-d8a8-4a80-b30b-668798733c14
RG=rg-ai-gateway-sandbox
LOC=eastus2
SFX=8xz29
WS=mlw-sbx-team-$SFX
ST=stholdout$SFX
APIM=apim-sbx-$SFX
PIPELINE_ID=id-sbx-pipeline
EP1=income-clf-v1-$SFX
EP2=income-clf-v2-$SFX
MODEL=income-classifier   # registered model name (versions 1 and 2)
HERE=$(cd "$(dirname "$0")" && pwd)
az account set --subscription $S
az extension add -n ml --upgrade -y -o none 2>/dev/null || true

echo "== 1. The team's Azure ML workspace $WS"
az ml workspace show -n $WS -g $RG -o none 2>/dev/null || az ml workspace create -n $WS -g $RG -l $LOC -o none
WSID=$(az ml workspace show -n $WS -g $RG --query id -o tsv)
# The workspace stays private (no public network access). A managed online endpoint's deployment reaches the
# workspace's storage and registry through the workspace's managed network (private endpoints Azure ML creates),
# with outbound internet allowed for the model's packages. Inbound, the endpoint is called with Entra tokens only.
ISO=$(az ml workspace show -n $WS -g $RG --query managed_network.isolation_mode -o tsv 2>/dev/null || echo "")
echo "   public network access: $(az ml workspace show -n $WS -g $RG --query public_network_access -o tsv), managed network: ${ISO:-none}"
if [ "$ISO" != "allow_internet_outbound" ] && [ "$ISO" != "allow_only_approved_outbound" ]; then
  # Azure ML enables a managed network only on a workspace with no online endpoints: delete any left by an earlier
  # run (they could never deploy without it). They are created again in step 4.
  for E in $(az ml online-endpoint list -w $WS -g $RG --query "[].name" -o tsv); do
    echo "   deleting endpoint $E (made before the managed network)"
    az ml online-endpoint delete -n $E -w $WS -g $RG --yes -o none
  done
  echo "   switching the workspace to a managed network (allow internet outbound)"
  az ml workspace update -n $WS -g $RG --managed-network allow_internet_outbound -o none
fi
echo "   provisioning the managed network (5-10 minutes the first time)"
az ml workspace provision-network -n $WS -g $RG -o none
echo "   managed network: $(az ml workspace show -n $WS -g $RG --query managed_network.isolation_mode -o tsv)"

echo "== 2. Train v1 and v2 and write the hold-out file (public UCI Adult data)"
if [ -f "$HOME/classic-ml-out/test.csv" ] && grep -qs azureml-ai-monitoring "$HOME/classic-ml-out/model_v1/requirements.txt" \
   && grep -qs azureml-ai-monitoring "$HOME/classic-ml-out/model_v2/requirements.txt"; then
  echo "   already trained (re-run): keeping $HOME/classic-ml-out"; cat "$HOME/classic-ml-out.log" 2>/dev/null || true
else
  python3 -m pip install -q --user "mlflow==2.*" "scikit-learn==1.5.*" pandas numpy
  python3 "$HERE/classic-ml/train.py" "$HOME/classic-ml-out" | tee "$HOME/classic-ml-out.log"
fi

echo "== 3. Register both as MLflow models in the team's workspace"
for v in 1 2; do
  az ml model show -n $MODEL --version $v -w $WS -g $RG -o none 2>/dev/null \
    || az ml model create -n $MODEL --version $v --type mlflow_model --path "$HOME/classic-ml-out/model_v$v" \
         -w $WS -g $RG -o none
done

echo "== 4. Two endpoints, Microsoft Entra tokens only (auth mode aad_token: no keys)"
for v in 1 2; do
  EP=income-clf-v$v-$SFX
  az ml online-endpoint show -n $EP -w $WS -g $RG -o none 2>/dev/null \
    || az ml online-endpoint create -n $EP --auth-mode aad_token -w $WS -g $RG -o none
  STATE=$(az ml online-deployment show -n blue -e $EP -w $WS -g $RG --query provisioning_state -o tsv 2>/dev/null || echo "")
  if [ -n "$STATE" ] && [ "$STATE" != "Succeeded" ]; then
    echo "   deployment blue on $EP is $STATE: deleting it to deploy again"
    az ml online-deployment delete -n blue -e $EP -w $WS -g $RG --yes -o none
    STATE=""
  fi
  if [ -z "$STATE" ]; then
    # Smallest VM sizes first; another VM family when one runs out of quota (each family has its own core quota,
    # and Azure ML reserves extra cores for upgrades).
    DEPLOYED=""; RECREATED=""
    for SKU in Standard_DS2_v2 Standard_F2s_v2 Standard_E2s_v3 Standard_D2as_v4; do
      cat > "$HOME/dep-v$v.yml" <<YAML
\$schema: https://azuremlschemas.azureedge.net/latest/managedOnlineDeployment.schema.json
name: blue
endpoint_name: $EP
model: azureml:$MODEL:$v
instance_type: $SKU
instance_count: 1
YAML
      echo "   deploying $MODEL:$v to $EP on $SKU"
      if az ml online-deployment create -f "$HOME/dep-v$v.yml" -w $WS -g $RG --all-traffic -o none 2>/tmp/dep.err; then
        DEPLOYED=$SKU; break
      fi
      if grep -q "private link feature" /tmp/dep.err && [ -z "${RECREATED:-}" ]; then
        # Created before the managed network existed: an endpoint made now uses it. It has no working deployment.
        echo "   $EP predates the managed network: recreating it"
        az ml online-endpoint delete -n $EP -w $WS -g $RG --yes -o none
        az ml online-endpoint create -n $EP --auth-mode aad_token -w $WS -g $RG -o none
        RECREATED=1
        if az ml online-deployment create -f "$HOME/dep-v$v.yml" -w $WS -g $RG --all-traffic -o none 2>/tmp/dep.err; then
          DEPLOYED=$SKU; break
        fi
      fi
      if grep -q "Not enough quota" /tmp/dep.err; then
        echo "   no quota for $SKU, trying the next size"
        az ml online-deployment delete -n blue -e $EP -w $WS -g $RG --yes -o none 2>/dev/null || true
      else
        cat /tmp/dep.err; exit 1
      fi
    done
    [ -n "$DEPLOYED" ] || { echo "No VM size had quota: request quota for one of them (aka.ms/oe-tsg#error-outofquota)"; exit 1; }
  fi
done

echo "== 5. The data owner's storage, the hold-out file (private container)"
az storage account show -n $ST -g $RG -o none 2>/dev/null \
  || az storage account create -n $ST -g $RG -l $LOC --sku Standard_LRS --kind StorageV2 \
       --allow-blob-public-access false --min-tls-version TLS1_2 -o none
STID=$(az storage account show -n $ST -g $RG --query id -o tsv)
ME=$(az ad signed-in-user show --query id -o tsv)
az role assignment create --assignee-object-id $ME --assignee-principal-type User \
  --role "Storage Blob Data Contributor" --scope $STID -o none 2>/dev/null || true
sleep 30   # role propagation
az storage container create -n holdout --account-name $ST --auth-mode login -o none
az storage blob upload --account-name $ST -c holdout -n adult/v1/test.csv -f "$HOME/classic-ml-out/test.csv" \
  --auth-mode login --overwrite -o none

echo "== 6. Grants for the platform"
PIPE=$(az identity show -n $PIPELINE_ID -g $RG --query principalId -o tsv)
APIM_MI=$(az apim show -n $APIM -g $RG --query identity.principalId -o tsv)
ROLE="Azure ML endpoint scorer (platform)"
if ! az role definition list --name "$ROLE" --scope "/subscriptions/$S/resourceGroups/$RG" --query "[0].id" -o tsv | grep -q .; then
  cat > "$HOME/scorer-role.json" <<JSON
{"Name": "$ROLE", "IsCustom": true,
 "Description": "Score an Azure ML online endpoint (Microsoft Entra token), nothing else.",
 "Actions": [], "NotActions": [],
 "DataActions": ["Microsoft.MachineLearningServices/workspaces/onlineEndpoints/score/action"], "NotDataActions": [],
 "AssignableScopes": ["/subscriptions/$S/resourceGroups/$RG"]}
JSON
  az role definition create --role-definition "$HOME/scorer-role.json" -o none
  sleep 30
fi
for EP in $EP1 $EP2; do
  EPID=$(az ml online-endpoint show -n $EP -w $WS -g $RG --query id -o tsv)
  for P in $APIM_MI $PIPE; do
    az role assignment create --assignee-object-id $P --assignee-principal-type ServicePrincipal \
      --role "$ROLE" --scope $EPID -o none 2>/dev/null || true
  done
done
az role assignment create --assignee-object-id $PIPE --assignee-principal-type ServicePrincipal \
  --role "Storage Blob Data Reader" --scope "$STID/blobServices/default/containers/holdout" -o none 2>/dev/null || true

echo "== Values for the onboarding requests"
SHA=$(sha256sum "$HOME/classic-ml-out/test.csv" | cut -d' ' -f1)
for v in 1 2; do
  EP=income-clf-v$v-$SFX
  echo "--- income-clf-v$v"
  echo "Endpoint base URL:        $(az ml online-endpoint show -n $EP -w $WS -g $RG --query scoring_uri -o tsv)"
  echo "Provider model ID:        azureml:$MODEL:$v"
  echo "Endpoint resource ID:     $(az ml online-endpoint show -n $EP -w $WS -g $RG --query id -o tsv)"
done
echo "--- both"
echo "Evaluation dataset reference: https://$ST.blob.core.windows.net/holdout/adult/v1/test.csv"
echo "Evaluation dataset version:   v1"
echo "Evaluation dataset SHA-256:   $SHA"
echo "Target column and positive class: income = >50K"
echo "Sensitive features:           sex, race"
echo "Metrics from training (for the pack's thresholds): see $HOME/classic-ml-out.log"
echo
echo "Delete afterwards: az ml online-endpoint delete -n $EP1 -w $WS -g $RG --yes; az ml online-endpoint delete -n $EP2 -w $WS -g $RG --yes"
