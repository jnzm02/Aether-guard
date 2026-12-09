#!/usr/bin/env bash
# End-to-end test of the autoscaler alerts in a THROWAWAY kind cluster.
#
# It deploys k8s/ through the e2e/kind overlay (which breaks things on purpose),
# then checks every layer for real:
#   1. kube-state-metrics → Prometheus sees the HPAs
#   2. Prometheus fires AutoscalerAtMax, AutoscalerUnableToScale, ScaledPodsPending
#   3. Alertmanager routes them to aether-guard-humans (never to the agent)
#   4. The agent, if one reaches it anyway, answers IGNORE + capacity_limit /
#      autoscaler_misconfigured and escalates (requires_human)
#   5. ScaleOutWithoutLoad at maxReplicas → the agent's live headroom query
#      against Prometheus says "no room" → IGNORE, never RESTART
#
# AutoscalerFlapping and the leak branch of ScaleOutWithoutLoad need 30+ minutes
# of real scaling history; they are covered by promtool and unit tests instead.
#
# Takes ~20 minutes (image builds + the alerts' 10-minute `for:`).
# Never touches another cluster: it creates its own and refuses non-kind contexts.
#
# Usage: scripts/kind-autoscaler-e2e.sh
#   E2E_CLUSTER=name   cluster name (default aether-guard-e2e)
#   KEEP_CLUSTER=1     keep the cluster afterwards (default: delete it)
#   SKIP_BUILD=1       reuse aether-guard/*:latest images already loaded
set -euo pipefail

CLUSTER="${E2E_CLUSTER:-aether-guard-e2e}"
CTX="kind-${CLUSTER}"
NS=aether-guard
ROOT="$(cd "$(dirname "$0")/.." && pwd)"
K=(kubectl --context "$CTX")
RUN_ID="e2e-$(date +%s)"
PF_PIDS=()
FAILURES=0

step() { printf '\n\033[1m== %s\033[0m\n' "$*"; }
pass() { printf '  \033[32mPASS\033[0m %s\n' "$*"; }
bad()  { printf '  \033[31mFAIL\033[0m %s\n' "$*"; FAILURES=$((FAILURES + 1)); }
die()  { printf '\033[31mERROR\033[0m %s\n' "$*" >&2; exit 1; }

cleanup() {
  for pid in "${PF_PIDS[@]:-}"; do [[ -n "$pid" ]] && kill "$pid" 2>/dev/null || true; done
  if [[ "${KEEP_CLUSTER:-0}" != "1" ]]; then
    echo "Deleting cluster ${CLUSTER} (KEEP_CLUSTER=1 to keep it)"
    kind delete cluster --name "$CLUSTER" >/dev/null 2>&1 || true
  else
    echo "Cluster kept: kubectl --context ${CTX} -n ${NS} get pods"
  fi
}

[[ "$CTX" == kind-* ]] || die "refusing: ${CTX} is not a kind context"
for tool in kind kubectl docker curl python3; do
  command -v "$tool" >/dev/null || die "missing tool: $tool"
done

# ── 1. Cluster ────────────────────────────────────────────────────────────────
step "Cluster ${CLUSTER}"
if ! kind get clusters 2>/dev/null | grep -qx "$CLUSTER"; then
  kind create cluster --name "$CLUSTER" --wait 120s
fi
trap cleanup EXIT

# ── 2. Images ─────────────────────────────────────────────────────────────────
if [[ "${SKIP_BUILD:-0}" != "1" ]]; then
  step "Build + load images"
  docker build -q -t aether-guard/target-service:latest -f "$ROOT/services/target-service/Dockerfile" "$ROOT"
  docker build -q -t aether-guard/listener:latest "$ROOT/services/listener"
  docker build -q -t aether-guard/agent:latest "$ROOT/services/agent"
  for img in target-service listener agent; do
    kind load docker-image "aether-guard/${img}:latest" --name "$CLUSTER"
  done
fi

# ── 3. metrics-server + stack ─────────────────────────────────────────────────
step "metrics-server"
bash "$ROOT/scripts/kind-metrics-server.sh" "$CTX"

step "Deploy k8s/ via the e2e/kind overlay"
"${K[@]}" apply -k "$ROOT/e2e/kind"
for d in kube-state-metrics prometheus alertmanager listener agent target-service; do
  "${K[@]}" -n "$NS" rollout status "deployment/$d" --timeout=300s
done

# ── 4. Port-forwards ──────────────────────────────────────────────────────────
forward() {  # service local:remote
  "${K[@]}" -n "$NS" port-forward "svc/$1" "$2" >/dev/null 2>&1 &
  PF_PIDS+=("$!")
}
forward prometheus 19090:9090
forward alertmanager 19093:9093
forward listener 18081:8081
forward agent 18082:8082
sleep 3

PROM=http://127.0.0.1:19090 AM=http://127.0.0.1:19093
LISTENER=http://127.0.0.1:18081 AGENT=http://127.0.0.1:18082

promq() {  # PromQL → number of result series
  curl -fsS --get "$PROM/api/v1/query" --data-urlencode "query=$1" \
    | python3 -c 'import json,sys; print(len(json.load(sys.stdin)["data"]["result"]))'
}

# True when a PromQL query returns at least N series (re-queried on every call).
prom_has() {  # min-series query
  (( $(promq "$2") >= $1 ))
}

wait_for() {  # description timeout_s command... (the command is re-run each poll)
  local what="$1" timeout="$2"; shift 2
  local deadline=$(( $(date +%s) + timeout ))
  until "$@" >/dev/null 2>&1; do
    (( $(date +%s) < deadline )) || return 1
    sleep 15
  done
}

# Inject an alert straight into the listener (as a misrouted Alertmanager would).
inject() {  # alertname extra-labels-json
  python3 - "$1" "$2" "$RUN_ID" <<'PY' | curl -fsS -X POST "$LISTENER/webhook" -H 'content-type: application/json' -d @- >/dev/null
import json, sys, datetime
name, extra, run = sys.argv[1], json.loads(sys.argv[2]), sys.argv[3]
labels = {"alertname": name, "severity": "warning", "category": "autoscaler",
          "namespace": "aether-guard", "e2e_run": run, **extra}
now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
print(json.dumps({"version": "4", "status": "firing", "receiver": "e2e",
                  "alerts": [{"status": "firing", "labels": labels, "annotations": {},
                              "startsAt": now, "fingerprint": f"{run}-{name}"}]}))
PY
}

# Print the agent's analysis of an injected alert as JSON (fails until it exists).
analysis_of() {  # alertname
  curl -fsS "$AGENT/analyses?limit=200" | python3 -c '
import json, sys
name, run = sys.argv[1], sys.argv[2]
hits = [a for a in json.load(sys.stdin)["analyses"]
        if a.get("alertname") == name and (a.get("alert_labels") or {}).get("e2e_run") == run]
if not hits: sys.exit(1)
print(json.dumps(hits[-1]))' "$1" "$RUN_ID"
}

check_analysis() {  # alertname python-assertions (variable `a`)
  local json
  if ! wait_for "agent analysis of $1" 180 analysis_of "$1"; then
    bad "agent never analysed injected $1"; return
  fi
  json="$(analysis_of "$1")"
  if python3 -c "import json,sys; a=json.loads(sys.argv[1]); $2" "$json"; then
    pass "agent: $1 → $(python3 -c 'import json,sys; a=json.loads(sys.argv[1]); print(a["action"], a["root_cause"], a.get("rule_name","-"), "escalation:", (a.get("escalation") or {}).get("reason"))' "$json")"
  else
    bad "agent: $1 → unexpected analysis: $json"
  fi
}

# ── 5. kube-state-metrics → Prometheus ────────────────────────────────────────
step "Prometheus sees the autoscalers"
if wait_for "KSM series" 180 prom_has 2 'kube_horizontalpodautoscaler_spec_max_replicas{namespace="aether-guard"}'; then
  pass "kube_horizontalpodautoscaler_* present for both HPAs"
else
  bad "no kube_horizontalpodautoscaler_* series (kube-state-metrics scrape?)"
fi

# ── 6. Agent handling (runs while the real alerts are still pending) ─────────
step "Agent: platform alert that reached it anyway"
inject AutoscalerAtMax '{"horizontalpodautoscaler": "target-service", "service": "target-service"}'
check_analysis AutoscalerAtMax \
  'assert a["action"] == "IGNORE" and a["root_cause"] == "capacity_limit"; assert (a.get("escalation") or {}).get("reason") == "requires_human"; assert not (a.get("remediation") or {}).get("executed")'

step "Agent: ScaleOutWithoutLoad while the HPA is at maxReplicas (live headroom query)"
if wait_for "HPA at max" 300 prom_has 1 'kube_horizontalpodautoscaler_status_current_replicas{namespace="aether-guard",horizontalpodautoscaler="target-service"} >= on (namespace, horizontalpodautoscaler) kube_horizontalpodautoscaler_spec_max_replicas'; then
  inject ScaleOutWithoutLoad '{"horizontalpodautoscaler": "target-service", "service": "target-service", "app": "target-service"}'
  check_analysis ScaleOutWithoutLoad \
    'assert a["action"] == "IGNORE" and a["root_cause"] == "capacity_limit" and a.get("rule_name") == "SCALE_OUT_AT_MAX"; assert not (a.get("remediation") or {}).get("executed")'
else
  bad "target-service HPA never reached maxReplicas=2"
fi

# ── 7. Real alerts fire ──────────────────────────────────────────────────────
step "Prometheus fires the platform alerts (up to ~13 min: the rules wait 5–10m)"
for alert in ScaledPodsPending AutoscalerUnableToScale AutoscalerAtMax; do
  if wait_for "$alert firing" 900 prom_has 1 "ALERTS{alertname=\"$alert\",alertstate=\"firing\"}"; then
    pass "$alert firing"
  else
    bad "$alert did not fire"
  fi
done

# ── 8. Routing ───────────────────────────────────────────────────────────────
step "Alertmanager routes them to humans, not the agent"
sleep 20  # group_wait
curl -fsS "$AM/api/v2/alerts" | python3 -c '
import json, sys
want = {"ScaledPodsPending", "AutoscalerUnableToScale", "AutoscalerAtMax"}
seen = {}
for a in json.load(sys.stdin):
    name = a["labels"].get("alertname")
    if name in want:
        seen.setdefault(name, set()).update(r["name"] for r in a.get("receivers", []))
ok = True
for name in sorted(want):
    receivers = seen.get(name, set())
    good = receivers == {"aether-guard-humans"}
    ok &= good
    where = sorted(receivers) if receivers else "not in Alertmanager"
    print(("  \033[32mPASS\033[0m " if good else "  \033[31mFAIL\033[0m ") + f"{name} → {where}")
sys.exit(0 if ok else 1)' || FAILURES=$((FAILURES + 1))

# The agent only saw the two injected alerts, never the real ones.
if curl -fsS "$AGENT/analyses?limit=500" | python3 -c '
import json, sys
leaked = [a["alertname"] for a in json.load(sys.stdin)["analyses"]
          if a.get("alertname") in ("ScaledPodsPending", "AutoscalerUnableToScale", "AutoscalerAtMax")
          and "e2e_run" not in (a.get("alert_labels") or {})]
print(leaked); sys.exit(1 if leaked else 0)' >/dev/null; then
  pass "agent received none of the real platform alerts"
else
  bad "a real platform alert reached the agent"
fi

step "Result"
if (( FAILURES == 0 )); then
  echo "ALL CHECKS PASSED"
else
  echo "${FAILURES} CHECK(S) FAILED"
  exit 1
fi
