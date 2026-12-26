#!/usr/bin/env python3
"""Generate the Grafana alert rules for the LLM servers (folder "LLM Alerts", group "llm-alerts"):

  kubernetes/grafana/alerting-llm-configmap.yml   ConfigMap grafana-alerting-llm, key llm-alerts.yaml
  kubernetes/grafana/deployment.yml               only the value of the annotation checksum/alerting
  kubernetes/grafana/callmebot-relay.yml          only the value of the annotation checksum/relay

The rules use the contact point "callmebot" of gen-jellyfin-monitoring.py by rule-level routing. Every rule covers
every server: one series per label `server`, so a new server needs no new rule. Grafana reads alert files and the
relay reads its code only at start: the checksums restart the pods when a file changes. Run this script again after
gen-jellyfin-monitoring.py or an edit of callmebot-relay-configmap.yml.

Run from anywhere: python3 scripts/gen-llm-alerts.py     Test: python3 scripts/test-llm-alerts.py
"""
import hashlib
import json
import re
from pathlib import Path

GRAFANA = Path(__file__).resolve().parent.parent / "kubernetes" / "grafana"
DS_UID = "PBFA97CFB590B2093"
REPEAT = {"critical": "4h", "warning": "12h"}

# ---------------------------------------------------------------------------------------------
# PromQL. A rule fires while its value is > 0; a healthy server has the value 0, a server that is off has none.
# A model runs: not stopped or loading (then llm_model_info is absent), not a llama-server router without a model of
# its own ("none"), not unloaded after idling, and the collector still writes (old values prove nothing).
MODEL_RUNS = ('max by (server) (llm_model_info{model_file!~"|none"}) '
              "unless on (server) (max by (server) (llm_model_sleeping) == 1) "
              "unless on (server) (time() - max by (server) (llm_model_info_last_run_timestamp_seconds) > 300)")
GPU_MEMORY = 'sum by (server) ({__name__=~"nvidia_smi_memory_used_bytes|llm_gpu_memory_used_bytes"})'
NO_GPU = (f"({MODEL_RUNS} unless on (server) ({GPU_MEMORY} > 4e9)) "
          "or on (server) (0 * max by (server) (llm_server_up))")
SECONDS = "sum by (server) (increase(llamacpp:tokens_predicted_seconds_total[10m]))"
SLOW = (f"(sum by (server) (increase(llamacpp:tokens_predicted_total[10m])) / {SECONDS} < bool 15) "
        f"* on (server) ({SECONDS} > bool 20) "
        "* on (server) (max_over_time(sum by (server) (llamacpp:requests_processing)[20m:15s]) <= bool 1)")
STALE = ("((time() - max by (server) (llm_model_info_last_run_timestamp_seconds)) > bool 300) "
         'or on (server) (max by (server) (up{job="llm-node"}) == 1)')

# ---------------------------------------------------------------------------------------------
# The rule table. keep = keep firing for this long after the last hit; paused=True switches a rule off.
RULES = [
    dict(uid="llm-no-gpu", title="LlmRunningWithoutGpu", expr=NO_GPU, wait="5m", severity="critical",
         summary="the model runs, but no GPU memory in use, or GPU not readable",
         description="It probably answers from the CPU, very slowly. On the server run nvidia-smi (AMD: amd-smi). "
                     "If that fails, reboot the server. If it works, restart the LLM service."),
    dict(uid="llm-far-too-slow", title="LlmFarTooSlow", expr=SLOW, wait="5m", keep="1h", severity="warning",
         summary="the model writes less than 15 tokens/s with one request at a time",
         description="That is CPU speed. On the server check nvidia-smi (AMD: amd-smi): is the GPU in use, too hot, "
                     "or busy with another program? Then restart the LLM service."),
    dict(uid="llm-metrics-stale", title="LlmMetricsStale", expr=STALE, wait="5m", severity="warning",
         summary="the LLM values are missing or older than 5 minutes",
         description="The other LLM alerts are blind for this server. On the server run: "
                     "systemctl status llm-model-info.timer llm-model-info.service"),
]

# uids of rules that were removed from RULES. File provisioning only adds and updates, so a rule dropped from the table
# stays in Grafana's database and keeps firing until its uid is named here.
DELETED_RULES = []


def rule(uid, title, expr, wait, severity, summary, description, keep=None, paused=False):
    return {
        "uid": uid,
        "title": title,
        "condition": "C",
        "data": [
            {"refId": "A", "relativeTimeRange": {"from": 900, "to": 0}, "datasourceUid": DS_UID,
             "model": {"refId": "A", "expr": expr, "instant": True, "range": False,
                       "intervalMs": 15000, "maxDataPoints": 43200}},
            {"refId": "C", "relativeTimeRange": {"from": 0, "to": 0}, "datasourceUid": "__expr__",
             "model": {"refId": "C", "type": "threshold", "expression": "A",
                       "conditions": [{"evaluator": {"type": "gt", "params": [0]}}]}},
        ],
        "for": wait,
        **({"keepFiringFor": keep} if keep else {}),
        "noDataState": "OK",
        "execErrState": "KeepLast",
        "labels": {"severity": severity, "project": "llm-alerts"},
        "annotations": {"summary": "{{ .Labels.server }}: " + summary, "description": description},
        "isPaused": paused,
        "notification_settings": {"receiver": "callmebot", "group_by": ["alertname"],
                                  "repeat_interval": REPEAT[severity]},
    }


def alerting():
    out = {"apiVersion": 1}
    if RULES:
        out["groups"] = [{"orgId": 1, "name": "llm-alerts", "folder": "LLM Alerts", "interval": "1m",
                          "rules": [rule(**r) for r in RULES]}]
    if DELETED_RULES:
        out["deleteRules"] = [{"orgId": 1, "uid": uid} for uid in DELETED_RULES]
    return out


def configmap():
    # JSON is valid YAML; Grafana's provisioning reader accepts it.
    body = "\n".join("    " + line for line in json.dumps(alerting(), indent=2, ensure_ascii=False).splitlines())
    return ("# Grafana alerting provisioning: rules for all LLM servers (contact point: alerting-configmap.yml).\n"
            "# Generated by scripts/gen-llm-alerts.py - edit the script, not this file.\n"
            "apiVersion: v1\nkind: ConfigMap\nmetadata:\n  name: grafana-alerting-llm\n  namespace: monitoring\n"
            f"  labels:\n    app: grafana\ndata:\n  llm-alerts.yaml: |\n{body}\n")


def with_checksum(name, key, *contents):
    """The manifest `name` with the sha256 of the contents as the value of its annotation `key`."""
    digest = hashlib.sha256(b"".join(contents)).hexdigest()
    text, n = re.subn(rf"(?m)^( +{key}: ).*$", rf'\g<1>"{digest}"', (GRAFANA / name).read_text())
    if n != 1:
        raise SystemExit(f"{name}: annotation {key} found {n} times, expected once")
    return text


def render():
    """{path: text} of every file this script writes."""
    rules = configmap()
    return {
        GRAFANA / "alerting-llm-configmap.yml": rules,
        GRAFANA / "deployment.yml": with_checksum(
            "deployment.yml", "checksum/alerting", (GRAFANA / "alerting-configmap.yml").read_bytes(), rules.encode()),
        GRAFANA / "callmebot-relay.yml": with_checksum(
            "callmebot-relay.yml", "checksum/relay", (GRAFANA / "callmebot-relay-configmap.yml").read_bytes()),
    }


if __name__ == "__main__":
    for path, text in render().items():
        path.write_text(text)
    print(f"{len(RULES)} rules written")
