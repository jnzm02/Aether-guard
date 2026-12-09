"""
Platform alerts: Prometheus alerts (k8s/rules/autoscaler_alerts.yml) that name a
problem no agent action can fix. Dependency-free on purpose: agent.py applies
this guard even when the V2 components (rules/policy) failed to import.
"""

# alertname → the only root cause the agent may record for it
ALERT_ROOT_CAUSES = {
    "AutoscalerAtMax": "capacity_limit",
    "ScaledPodsPending": "capacity_limit",
    "AutoscalerUnableToScale": "autoscaler_misconfigured",
    "AutoscalerFlapping": "autoscaler_misconfigured",
}

# Root causes only a human can fix: policy allows nothing but IGNORE, and
# escalation notifies a human whatever the confidence.
HUMAN_ONLY_ROOT_CAUSES = frozenset({"capacity_limit", "autoscaler_misconfigured"})


def enforce(analysis: dict, alertname: str) -> bool:
    """
    Force IGNORE + the platform root cause for a platform alert, whatever the RCA
    (rules, LLM, or a fallback) concluded. Returns True if anything changed.
    """
    cause = ALERT_ROOT_CAUSES.get(alertname)
    if cause is None:
        return False
    changed = analysis.get("action") != "IGNORE" or analysis.get("root_cause") != cause
    if changed:
        analysis["reasoning"] = (str(analysis.get("reasoning") or "") +
                                 f"\n[Platform alert {alertname}: overridden "
                                 f"{analysis.get('root_cause')}/{analysis.get('action')} → {cause}/IGNORE]")
        analysis["action"] = "IGNORE"
        analysis["root_cause"] = cause
        analysis["platform_override"] = True
    return changed
