# Nested cluster diagnostics, sourced by install.sh every loop and after failures.
# Not part of the pod restart checksum, so edits apply live.
kubectl get pods -A --no-headers | awk '{split($3, r, "/")} r[1] != r[2] && $4 != "Completed" {print $1, $2, $4}' |
  while read -r ns pod state; do
    log "not ready: $ns/$pod ($state)"
    kubectl -n "$ns" logs "$pod" --all-containers --prefix --tail=25 2>&1
    kubectl -n "$ns" logs "$pod" --all-containers --prefix --tail=25 --previous 2>/dev/null
  done
kubectl get events -A --field-selector type=Warning --sort-by=.lastTimestamp 2>/dev/null | tail -8
kubectl -n kagent get agents.api.kagent.dev -o jsonpath='{range .items[*]}{"agent "}{.metadata.name}{": "}{range .status.conditions[*]}{.type}={.status} {.reason} {.message}{" | "}{end}{"\n"}{end}' 2>&1
for pod in $(kubectl -n kagent get pods -o name | grep kagent-default) $(kubectl -n ate-system get pods -o name | grep -E 'atelet|ate-controller|ate-api-server'); do
  ns=kagent; case "$pod" in *atelet*|*ate-controller*|*ate-api-server*) ns=ate-system;; esac
  kubectl -n "$ns" logs "$pod" --all-containers --prefix --since=10m 2>/dev/null | grep -iE 'error|crash|golden|fail|panic|runsc|gvisor' | grep -v 'worker-support.sock\|no children to pick' | tail -12
done
