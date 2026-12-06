# Agent sync, sourced by install.sh every 15 seconds. Not part of the pod restart checksum.
# Applies the role keys, the static agents and the per-project agents swarm-api wants (pruning any
# Agent or MCP server this loop applied before that is no longer wanted), then pushes the live Agent
# list back to swarm-api for the registry.
api=http://swarm-api.agent-swarm.svc/internal
auth="Authorization: Bearer ${OPENAI_API_KEY}"
kubectl apply -f /swarm-secrets/tool-keys.yaml | grep -v unchanged
files=(-f /swarm/agents.yaml)
if curl -fsS -m 10 -H "$auth" "$api/agents.json" -o /tmp/dynamic-agents.json; then
  grep -q '"kind":"Agent"' /tmp/dynamic-agents.json && files+=(-f /tmp/dynamic-agents.json)
  kubectl apply -n kagent --prune --all \
    --prune-allowlist=api.kagent.dev/v1alpha3/Agent --prune-allowlist=api.kagent.dev/v1alpha3/RemoteMCPServer \
    "${files[@]}" | grep -v unchanged
else
  log "dynamic agents fetch failed"
fi
kubectl -n kagent get agents.api.kagent.dev -o json |
  curl -fsS -m 10 -X POST -H "$auth" -H 'Content-Type: application/json' --data-binary @- "$api/agents" >/dev/null ||
  log "agent registry push failed"
