#!/usr/bin/env bash
# Install metrics-server into a local kind cluster so HPAs can read CPU usage.
#
# Without it an HPA shows "<unknown>/70%" and never scales (condition
# ScalingActive=False, reason FailedGetResourceMetric). Managed clusters (EKS,
# GKE, AKS) usually need it installed too; kind never ships it.
#
# kind's kubelets use self-signed serving certs, hence --kubelet-insecure-tls.
# That flag is for local kind clusters only — never use it on a real cluster.
#
# Usage: scripts/kind-metrics-server.sh [kube-context]   (default: kind-aether-guard-local)
set -euo pipefail

CONTEXT="${1:-kind-aether-guard-local}"
VERSION="v0.7.2"
URL="https://github.com/kubernetes-sigs/metrics-server/releases/download/${VERSION}/components.yaml"

case "$CONTEXT" in
  kind-*) ;;
  *) echo "refusing: '$CONTEXT' is not a kind context (this script adds --kubelet-insecure-tls)" >&2; exit 1 ;;
esac

echo "Installing metrics-server ${VERSION} into context ${CONTEXT}"
kubectl --context "$CONTEXT" apply -f "$URL"
kubectl --context "$CONTEXT" -n kube-system patch deployment metrics-server --type=json \
  -p='[{"op":"add","path":"/spec/template/spec/containers/0/args/-","value":"--kubelet-insecure-tls"}]'
kubectl --context "$CONTEXT" -n kube-system rollout status deployment/metrics-server --timeout=120s
echo "Waiting for the metrics API..."
for _ in $(seq 1 30); do
  if kubectl --context "$CONTEXT" top nodes >/dev/null 2>&1; then
    kubectl --context "$CONTEXT" top nodes
    exit 0
  fi
  sleep 4
done
echo "metrics API not ready yet; check: kubectl --context $CONTEXT -n kube-system logs deploy/metrics-server" >&2
exit 1
