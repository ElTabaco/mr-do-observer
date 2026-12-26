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


def new_events(kinds, window):
    """New events per counter within the window: the value now minus the lowest value in the window, or minus the last
    value before the window if that was lower (a rise that a gap in the data hid). Unlike increase() it counts exactly,
    and a counter that was reset, or a file that came back with old values, is no event."""
    counter = f'llm_check_errors_total{{kind=~"{kinds}"}}'
    lowest = f"min_over_time({counter}[{window}])"
    return f"({counter} - ((last_over_time({counter}[7d] offset {window}) < {lowest}) or {lowest}))"


LOG_ERRORS = f"sum by (server, check, kind) ({new_events('error|hang|restart|gpu', '15m')})"
LOW_VRAM = f"sum by (server) ({new_events('low-vram', '15m')})"
NON_FINITE = f"sum by (server) ({new_events('non-finite', '24h')}) >= bool 3"

# The textfile keeps its last values while the server is off: a result counts only if it was judged after the last
# boot and the check still runs. A skipped question changes nothing.
FAILURES = 'max by (server) (llm_check_failures_in_a_row{check="answer"})'
WRONG = (f"(({FAILURES} >= 2) "
         'unless on (server) (max by (server) (llm_check_last_result_timestamp_seconds{check="answer"}) '
         "< max by (server) (node_boot_time_seconds)) "
         'unless on (server) (time() - max by (server) (llm_check_last_run_timestamp_seconds{check="answer"}) > 1800)) '
         f"or on (server) (0 * {FAILURES})")

# In order: every part of the check ran in the last 30 min, and both logs (serverlog, kernel) are there and readable.
CHECK_RUNS = ("(time() - min by (server) (llm_check_last_run_timestamp_seconds) < 1800) "
              "and on (server) (sum by (server) (llm_check_read_ok) == 2)")
NOT_RUNNING = (f"((max by (server) (llm_server_up) == 1) unless on (server) ({CHECK_RUNS})) "
               "or on (server) (0 * max by (server) (llm_server_up))")

# The engine hangs, in three ways:
# NO_ANSWER  the service runs, but neither /metrics nor /slots answers (a llama-server router, "none", refuses both and
#            is healthy).
# NO_ENGINE  the service runs, but /props gives no answer. Strata refuses it while its engine is dead or loads, although
#            its front-end still answers /metrics. An engine that it unloaded on purpose is healthy: /props answers.
# STUCK      a slot is busy and no token value of the server moves. Strata shows nothing while a request runs, so the
#            window and the wait together, 20 min, have to be longer than its longest answer.
SERVICE_RUNS = 'max by (server) (node_systemd_unit_state{name=~"(llama|strata)-server[.]service",state="active"}) == 1'
FRESH = "time() - max by (server) (llm_model_info_last_run_timestamp_seconds) < 300"
NO_ANSWER = (f'({SERVICE_RUNS}) unless on (server) (max by (server) (up{{job="llm-llamacpp"}}) == 1) '
             'unless on (server) llm_slot_processing unless on (server) llm_model_info{model_file="none"}')
NO_ENGINE = f"({SERVICE_RUNS}) and on (server) (max by (server) (llm_server_up) == 0) and on (server) ({FRESH})"
MOVED = " ".join(f"unless on (server) (max by (server) (changes({m}[5m])) > 0)" for m in (
    "llm_slot_context_tokens", "llm_slot_decoded_tokens",
    "llamacpp:prompt_tokens_total", "llamacpp:tokens_predicted_total"))
STUCK = f"(max by (server) (min_over_time(llm_slot_processing[5m])) == 1) and on (server) ({FRESH}) {MOVED}"
# A hang on the question of the on-server check is told by LlmWrongAnswers.
HANGS = (f"(({NO_ANSWER}) or ({NO_ENGINE}) or ({STUCK})) unless on (server) (({WRONG}) > 0) "
         "or on (server) (0 * max by (server) (llm_server_up))")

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
    dict(uid="llm-hangs", title="LlmHangs", expr=HANGS, wait="15m", severity="critical",
         summary="the LLM service runs, but its engine does not answer, or a request makes no progress",
         description="On the server restart the active service: strata-server if it is active, otherwise llama-server. "
                     "If it hangs again, reboot and check the GPU: nvidia-smi (AMD: amd-smi). An answer that takes "
                     "over 20 min can look the same."),
    # From the check that runs on the server every 5 minutes (llm_check_* metrics).
    dict(uid="llm-log-errors", title="LlmLogErrors", expr=LOG_ERRORS, wait="0s", keep="1h", severity="critical",
         summary='new log entries of kind "{{ .Labels.kind }}" (check "{{ .Labels.check }}")',
         description="kernel = kernel log, serverlog = log of the LLM service. On the server read the last 2 hours: "
                     "journalctl -k --since -2h, and the log of the LLM service."),
    dict(uid="llm-low-vram", title="LlmLowVram", expr=LOW_VRAM, wait="0s", keep="1h", severity="warning",
         summary="the LLM service reports too little free GPU memory",
         description="Another program may use the GPU: check nvidia-smi (AMD: amd-smi) and stop it, or give the model "
                     "a smaller context."),
    dict(uid="llm-non-finite", title="LlmNonFiniteLogits", expr=NON_FINITE, wait="0s", severity="warning",
         summary="broken numbers (NaN) in the model output, 3 times or more in 24 h",
         description="Answers can be nonsense. Restart the LLM service. If it comes back, check the GPU: temperature, "
                     "memory errors, driver."),
    dict(uid="llm-wrong-answers", title="LlmWrongAnswers", expr=WRONG, wait="0s", severity="critical",
         summary="the test question failed 2 times or more in a row",
         description="Do not trust this model now. Ask it something yourself and restart the LLM service. If it stays "
                     "wrong, go back to the last setup that worked. This ends with the next right answer to the test "
                     "question, at the earliest about 10 quiet minutes after the restart."),
    dict(uid="llm-check-not-running", title="LlmCheckNotRunning", expr=NOT_RUNNING, wait="30m", severity="warning",
         summary="the LLM runs, but the check on the server does not, or it cannot read the logs",
         description="Log errors and wrong answers may go unnoticed now. On the server look for the timer of the "
                     "check: systemctl list-timers. If it runs, a part of a log was lost in the last hour: then this "
                     "ends by itself."),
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
