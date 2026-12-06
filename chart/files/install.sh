#!/bin/bash
# Installs kagent + Agent Substrate into the nested k3s and keeps the swarm agents applied.
set -uo pipefail
export KUBECONFIG=/shared/kubeconfig.yaml
log() { echo "[installer $(date +%T)] $*"; }

until [ -s "$KUBECONFIG" ] && kubectl get --raw=/readyz >/dev/null 2>&1; do
  log "waiting for nested k3s"; sleep 5
done

if [ ! -x /tmp/kagent ]; then
  curl -fsSL -o /tmp/kagent "https://github.com/kagent-dev/kagent/releases/download/v${KAGENT_VERSION}/kagent-linux-amd64"
  chmod +x /tmp/kagent
fi

cat > /tmp/kagent-config.yaml <<CFG
install:
  defaultModelProvider: OpenAI
  kagent:
    repository: oci://ghcr.io/kagent-dev/kagent/helm/
    version: "${KAGENT_VERSION}"
    valuesFiles: [/swarm/kagent-values.yaml]
  substrate:
    repository: oci://ghcr.io/kagent-dev/substrate/helm/
    version: "${SUBSTRATE_VERSION}"
CFG

# Registry sync loop; starts once kagent is installed (marker file below).
( while true; do [ -f /tmp/installed ] && source /swarm/sync.sh; sleep 15; done ) &

wanted=$(cat /swarm/kagent-values.yaml /tmp/kagent-config.yaml | sha256sum | cut -c1-16)
while true; do
  installed=$(kubectl -n kube-system get configmap swarm-installer-state -o jsonpath='{.data.hash}' 2>/dev/null || true)
  if [ "$installed" != "$wanted" ]; then
    log "installing kagent ${KAGENT_VERSION} + substrate ${SUBSTRATE_VERSION}"
    # A k3s restart mid-install leaves Helm release locks behind; this loop is the only Helm user.
    kubectl delete secret -A -l 'owner=helm,status in (pending-install,pending-upgrade,pending-rollback)'
    if /tmp/kagent --config /tmp/kagent-config.yaml install --provider OpenAI --profile minimal --timeout 20m; then
      kubectl -n kube-system create configmap swarm-installer-state --from-literal=hash="$wanted" --dry-run=client -o yaml | kubectl apply -f -
      log "install finished"
    else
      log "install failed"
      source /swarm/status.sh
      log "retrying in 60s"; sleep 60; continue
    fi
  fi
  touch /tmp/installed
  # Fixed NodePorts so the outer Service can reach the UI and the controller API.
  kubectl -n kagent patch service kagent-ui --type merge \
    -p '{"spec":{"type":"NodePort","ports":[{"name":"ui","port":8080,"targetPort":8080,"nodePort":30080}]}}' >/dev/null || log "ui patch failed"
  kubectl -n kagent patch service kagent-controller --type merge \
    -p '{"spec":{"type":"NodePort","ports":[{"name":"controller","port":8083,"targetPort":8083,"nodePort":30083}]}}' >/dev/null || log "controller patch failed"
  kubectl apply -f /swarm/agents.yaml >/dev/null && log "agents applied" || log "agents apply failed"
  source /swarm/status.sh
  sleep 120
done
