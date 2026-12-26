#!/usr/bin/env python3
"""Test the LLM alert rules of scripts/gen-llm-alerts.py with real Prometheus evaluation (promtool test rules).

Every scenario feeds synthetic series (15 s scrape interval) to ALL rules of the table and states which alerts
fire, for which server, at which minute: an alert that is not named must not fire. The manifests are checked
too: generated files up to date, both alert ConfigMaps mounted, checksums right. When all rules are deleted (rolled
back, see hosts/llm-server/README.md), only the manifests are checked.

Run: PROMTOOL=/path/to/promtool python3 scripts/test-llm-alerts.py [-v]
Needs PyYAML and the promtool of the Prometheus version in kubernetes/prometheus/deployment.yml (default: PATH).
"""
import hashlib
import importlib.util
import inspect
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parent.parent
GRAFANA = ROOT / "kubernetes" / "grafana"
PROMTOOL = os.environ.get("PROMTOOL", "promtool")

spec = importlib.util.spec_from_file_location("gen_llm_alerts", ROOT / "scripts" / "gen-llm-alerts.py")
gen = importlib.util.module_from_spec(spec)
spec.loader.exec_module(gen)
RULES = {r["title"]: r for g in gen.alerting().get("groups", []) for r in g["rules"]}
needs_rules = unittest.skipUnless(RULES, "the table is empty (rolled back): only the files are checked")

ALPHA, BETA, GAMMA = "mr-alpha-server", "mr-beta-server", "mr-gamma-server"
GB = 10**9
OFF, GAP = "off", "gap"     # phases: the server is off | Prometheus itself was down (no stale marker)

SERIES = {
    "up": 'up{job="llm-node"',
    "engine": 'llm_server_up{job="llm-node"',
    "model": 'llm_model_info{job="llm-node",model_file="a.gguf"',
    "router": 'llm_model_info{job="llm-node",model_file="none"',
    "sleeping": 'llm_model_sleeping{job="llm-node"',
    "written": 'llm_model_info_last_run_timestamp_seconds{job="llm-node"',
    "nvidia": 'nvidia_smi_memory_used_bytes{job="llm-gpu-nvidia",uuid="u1"',
    "amd": 'llm_gpu_memory_used_bytes{gpu="0",job="llm-node"',
    "tokens": 'llamacpp:tokens_predicted_total{job="llm-llamacpp"',
    "seconds": 'llamacpp:tokens_predicted_seconds_total{job="llm-llamacpp"',
    "requests": 'llamacpp:requests_processing{job="llm-llamacpp"',
}
# A healthy, busy server: 80 tokens/s, one request at a time. tokens / seconds: increase per 15 s.
HEALTHY = {"up": 1, "engine": 1, "model": 1, "router": None, "sleeping": 0, "written": "clock", "nvidia": 30 * GB,
           "amd": None, "tokens": 1200, "seconds": 15, "requests": 1}
IDLE = {"tokens": 0, "seconds": 0, "requests": 0}
AMD = {"nvidia": None, "amd": 30 * GB}
NO_GPU = {"nvidia": None}
CPU_SPEED = {"tokens": 135}                                 # 9 tokens/s
ENGINE_STOPPED = {"engine": 0, "model": None, "sleeping": None, "nvidia": 0.3 * GB,
                  "tokens": None, "seconds": None, "requests": None}


def server(name, *phases):
    """The series of one LLM server. A phase is (minutes, state): OFF, GAP, or the changes against HEALTHY.
    None = series missing; written: "clock" = the collector runs, "frozen" = its file keeps the last value."""
    out = {}
    for key, metric in SERIES.items():
        parts, now, total, stamp, present = [], 0, 0, 0, False
        for minutes, state in phases:
            n = round(minutes * 4)
            if state == OFF:
                value = 0 if key == "up" else None
            else:
                value = None if state == GAP else {**HEALTHY, **state}[key]
            if value is None and state == GAP:
                parts.append(f"_x{n}")
            elif value is None:                             # the next scrape marks the series as stale
                parts.append("stale" + (f" _x{n - 1}" if n > 1 else "") if present else f"_x{n}")
                present, total = False, 0
            else:
                start, step = value, 0
                if value == "clock":
                    start, step, stamp = now * 60, 15, (now + minutes) * 60 - 15
                elif value == "frozen":
                    start = stamp
                elif key in ("tokens", "seconds"):
                    start, step, total = total, value, total + value * n
                parts.append(f"{start:.0f}+{step}x{n - 1}")
                present = True
            now += minutes
        if any(not p.startswith("_") for p in parts):
            out[f'{metric},server="{name}"}}'] = " ".join(parts)
    return out


def alert(name, server_name, **labels):
    labels = {"alertname": name, "alertstate": "firing", "server": server_name, **RULES[name]["labels"], **labels}
    return "ALERTS{" + ",".join(f'{k}="{v}"' for k, v in sorted(labels.items())) + "}"


def expr(name):
    return RULES[name]["data"][0]["model"]["expr"]


def promtool(series, checks):
    """Run promtool; checks = [(minute, PromQL, {series: value})]. Returns "" or promtool's failure report."""
    rules = [{"alert": name, "expr": f"({expr(name)}) > 0", "for": r["for"], "labels": r["labels"],
              **({"keep_firing_for": r["keepFiringFor"]} if "keepFiringFor" in r else {})}
             for name, r in RULES.items()]
    test = {"interval": "15s", "input_series": [{"series": k, "values": v} for k, v in series.items()],
            "promql_expr_test": [{"expr": e, "eval_time": f"{round(m * 60)}s",
                                  "exp_samples": [{"labels": k, "value": v} for k, v in want.items()]}
                                 for m, e, want in checks]}
    with tempfile.TemporaryDirectory() as tmp:
        Path(tmp, "rules.json").write_text(json.dumps(
            {"groups": [{"name": "llm-alerts", "interval": "1m", "rules": rules}]}))
        Path(tmp, "test.json").write_text(json.dumps(
            {"rule_files": ["rules.json"], "evaluation_interval": "1m", "tests": [test]}))
        p = subprocess.run([PROMTOOL, "test", "rules", "test.json"], cwd=tmp, capture_output=True, text=True)
    return "" if p.returncode == 0 else p.stdout + p.stderr


@needs_rules
class Scenario(unittest.TestCase):
    def firing(self, series, **at):
        """firing(series, m5=[alert(...)], m30=[]): exactly these alerts fire at minute 5, none at minute 30."""
        checks = [(int(m[1:]), 'ALERTS{alertstate="firing"}', dict.fromkeys(want, 1)) for m, want in at.items()]
        self.assertEqual(promtool(series, checks), "")

    def value(self, series, minute, name, want):
        """The rule's own expression at this minute: want = {server: value}; a server not named has no value."""
        self.assertEqual(promtool(series, [(minute, expr(name), {f'{{server="{k}"}}': v for k, v in want.items()})]),
                         "")


class Healthy(Scenario):
    def test_busy_and_idle_servers_have_the_value_0_in_every_rule(self):
        series = {**server(ALPHA, (60, {})), **server(BETA, (60, {**AMD, **IDLE}))}
        for name in ("LlmRunningWithoutGpu", "LlmFarTooSlow", "LlmMetricsStale"):
            with self.subTest(name):
                self.value(series, 45, name, {ALPHA: 0, BETA: 0})
        self.firing(series, m1=[], m10=[], m59=[])

    def test_server_switched_off_has_no_value_and_no_alarm(self):
        series = server(ALPHA, (30, {}), (60, OFF))
        for name in ("LlmRunningWithoutGpu", "LlmFarTooSlow", "LlmMetricsStale"):
            with self.subTest(name):
                self.value(series, 60, name, {})
        self.firing(series, m31=[], m36=[], m89=[])

    def test_switched_on_again_with_the_old_file_still_there(self):
        # 10 h off; node-exporter serves the old file until the collector's first run, the model loads for 10 min.
        series = server(ALPHA, (30, {}), (600, OFF),
                        (1, {**ENGINE_STOPPED, "engine": 1, "model": 1, "written": "frozen"}),
                        (10, ENGINE_STOPPED), (30, {}))
        self.firing(series, m631=[], m632=[], m636=[], m641=[], m660=[])

    def test_scrape_gap_under_5_minutes(self):
        for gap in (OFF, GAP):
            with self.subTest(gap):
                self.firing(server(ALPHA, (30, {}), (4.5, gap), (30, {})), m32=[], m34=[], m35=[], m40=[], m60=[])


class RunningWithoutGpu(Scenario):
    def test_gpu_series_missing(self):
        series = {**server(ALPHA, (30, {}), (30, NO_GPU)), **server(BETA, (60, AMD))}
        self.firing(series, m34=[], m36=[alert("LlmRunningWithoutGpu", ALPHA)],
                    m59=[alert("LlmRunningWithoutGpu", ALPHA)])

    def test_gpu_series_missing_for_under_5_minutes(self):
        self.firing(server(ALPHA, (30, {}), (4.5, NO_GPU), (30, {})), m34=[], m36=[], m60=[])

    def test_low_vram_in_use(self):
        series = {**server(ALPHA, (30, {}), (30, {"nvidia": 0.5 * GB})),
                  **server(BETA, (30, AMD), (30, {"nvidia": None, "amd": 0.5 * GB}))}
        self.firing(series, m34=[], m36=[alert("LlmRunningWithoutGpu", ALPHA), alert("LlmRunningWithoutGpu", BETA)])

    def test_ends_when_the_gpu_is_back(self):
        self.firing(server(ALPHA, (30, NO_GPU), (30, {})), m29=[alert("LlmRunningWithoutGpu", ALPHA)], m31=[])

    def test_model_on_the_amd_gpu_beside_an_unused_nvidia_gpu(self):
        self.firing(server(ALPHA, (30, {"nvidia": 0.1 * GB, "amd": 30 * GB})), m20=[])

    def test_server_without_a_model(self):
        # engine stopped or loading | llama-server router with no model of its own | model unloaded after idling
        for name, state in (("stopped", ENGINE_STOPPED),
                            ("router", {**IDLE, "model": None, "router": 1, "nvidia": 0.3 * GB}),
                            ("sleeping", {**IDLE, "sleeping": 1, "nvidia": 0.3 * GB})):
            with self.subTest(name):
                self.firing(server(ALPHA, (30, state)), m10=[], m29=[])
                self.value(server(ALPHA, (30, state)), 20, "LlmRunningWithoutGpu", {ALPHA: 0})

    def test_third_server_needs_only_its_label(self):
        series = {**server(ALPHA, (30, {})), **server(BETA, (30, AMD)), **server(GAMMA, (30, NO_GPU))}
        self.firing(series, m10=[alert("LlmRunningWithoutGpu", GAMMA)])


class FarTooSlow(Scenario):
    def test_9_tokens_per_second(self):
        # Stays on for 1 h after the last slow answer: the speed is only known while the model writes.
        series = server(ALPHA, (30, {}), (20, CPU_SPEED), (120, IDLE))
        slow = [alert("LlmFarTooSlow", ALPHA)]
        self.firing(series, m30=[], m49=slow, m70=slow, m110=slow, m125=[], m160=[])

    def test_one_slow_answer_of_a_minute_is_enough(self):
        self.firing(server(ALPHA, (30, IDLE), (1, CPU_SPEED), (30, IDLE)), m40=[alert("LlmFarTooSlow", ALPHA)])

    def test_answer_of_17_tokens(self):
        # 17 tokens in 2 s: too short to judge.
        self.firing(server(ALPHA, (30, IDLE), (0.25, {"tokens": 17, "seconds": 2}), (30, IDLE)),
                    m31=[], m36=[], m39=[], m50=[])

    def test_two_long_requests_in_parallel(self):
        # Each request gets a share of the speed: load, not a fault. Also while the last 10 min still hold that time.
        both = {"tokens": 300, "seconds": 30, "requests": 2}
        self.firing(server(ALPHA, (30, {}), (30, both), (30, IDLE)), m36=[], m45=[], m59=[], m62=[], m67=[], m69=[])

    def test_15_tokens_per_second_is_the_limit(self):
        self.firing(server(ALPHA, (30, {"tokens": 226})), m29=[])
        self.firing(server(ALPHA, (30, {"tokens": 224})), m29=[alert("LlmFarTooSlow", ALPHA)])

    def test_engine_restarted(self):
        self.firing(server(ALPHA, (30, {}), (3, ENGINE_STOPPED), (30, {})), m31=[], m35=[], m40=[], m60=[])


class MetricsStale(Scenario):
    def test_collector_stopped(self):
        series = {**server(ALPHA, (30, {}), (30, {"written": "frozen"})), **server(BETA, (60, AMD))}
        stale = [alert("LlmMetricsStale", ALPHA)]
        self.firing(series, m34=[], m39=[], m41=stale, m59=stale)

    def test_old_values_of_a_stopped_collector_do_not_say_no_gpu(self):
        # The engine was stopped on purpose (GPU empty); the file still says that a model runs.
        series = server(ALPHA, (30, {}), (10, {"written": "frozen"}),
                        (60, {**ENGINE_STOPPED, "engine": 1, "model": 1, "written": "frozen"}))
        self.firing(series, m50=[alert("LlmMetricsStale", ALPHA)], m99=[alert("LlmMetricsStale", ALPHA)])

    def test_collector_never_ran(self):
        # Wanted: the host is scraped as an LLM server, but no LLM value arrives, so every other rule is blind.
        series = server(ALPHA, (30, {**dict.fromkeys(SERIES), "up": 1}))
        self.value(series, 3, "LlmMetricsStale", {ALPHA: 1})
        self.firing(series, m4=[], m6=[alert("LlmMetricsStale", ALPHA)])

    def test_only_node_exporter_down(self):
        # up is 0, the engine still answers on its own port: nothing to judge.
        state = {**dict.fromkeys(("engine", "model", "sleeping", "written")), "up": 0}
        self.firing(server(ALPHA, (30, {}), (30, state)), m40=[], m59=[])


@needs_rules
class Table(unittest.TestCase):
    def test_rules_fit_grafana_and_the_message(self):
        for name, r in RULES.items():
            with self.subTest(name):
                self.assertEqual((r["noDataState"], r["execErrState"]), ("OK", "KeepLast"))
                self.assertEqual(r["data"][1]["model"]["conditions"], [{"evaluator": {"type": "gt", "params": [0]}}])
                self.assertEqual(r["notification_settings"], {
                    "receiver": "callmebot", "group_by": ["alertname"],
                    "repeat_interval": {"critical": "4h", "warning": "12h"}[r["labels"]["severity"]]})
                text = r["annotations"]["summary"] + r["annotations"]["description"]
                self.assertTrue(r["annotations"]["summary"].startswith("{{ .Labels.server }}: "))
                self.assertNotIn("$", json.dumps(r), "Grafana replaces $NAME in provisioning files")
                self.assertLessEqual(len(text), 330, "too long for a phone message")
        self.assertEqual(len({r["uid"] for r in RULES.values()}), len(RULES))
        self.assertIn("no GPU memory in use, or GPU not readable",
                      RULES["LlmRunningWithoutGpu"]["annotations"]["summary"])

    def test_group(self):
        (group,) = gen.alerting()["groups"]
        self.assertEqual((group["name"], group["folder"], group["interval"]), ("llm-alerts", "LLM Alerts", "1m"))


@needs_rules
class Rollback(unittest.TestCase):
    def setUp(self):
        self.addCleanup(setattr, gen, "RULES", gen.RULES)
        self.addCleanup(setattr, gen, "DELETED_RULES", gen.DELETED_RULES)

    def test_one_rule_paused(self):
        gen.RULES = [dict(gen.RULES[0], paused=True), dict(gen.RULES[1], paused=False)]
        self.assertEqual([r["isPaused"] for r in gen.alerting()["groups"][0]["rules"]], [True, False])

    def changed(self, new, *tests):
        """Make this change at the end of the table in a copy of the files, then run this script there (or only these
        tests): it must still check the files. Returns the new alert file."""
        with tempfile.TemporaryDirectory() as tmp:
            for folder in ("scripts", "kubernetes", "hosts"):
                shutil.copytree(ROOT / folder, Path(tmp, folder))
            script = Path(tmp, "scripts", "gen-llm-alerts.py")
            code = script.read_text()
            self.assertEqual(code.count("\nDELETED_RULES = []\n"), 1)
            script.write_text(code.replace("\nDELETED_RULES = []\n", f"\n{new}\n"))
            subprocess.run([sys.executable, script], check=True, capture_output=True)
            p = subprocess.run([sys.executable, Path(tmp, "scripts", "test-llm-alerts.py"), "-v", *tests],
                               capture_output=True, text=True)
            self.assertEqual(p.returncode, 0, p.stderr)
            for name, _ in inspect.getmembers(Manifests, inspect.isfunction):
                if name.startswith("test_"):
                    self.assertRegex(p.stderr, rf"(?m)^{name} .*\.\.\. ok$")
            cm = yaml.safe_load(Path(tmp, "kubernetes", "grafana", "alerting-llm-configmap.yml").read_text())
        return json.loads(cm["data"]["llm-alerts.yaml"])

    def test_all_rules_deleted_as_in_the_readme(self):
        text = (ROOT / "hosts" / "llm-server" / "README.md").read_text()
        (deleted,) = re.findall(r"`(DELETED_RULES = \[.+?\])`", text, re.S)
        self.assertEqual({r["uid"] for r in self.changed(f"RULES = []\n{deleted}")["deleteRules"]},
                         {r["uid"] for r in RULES.values()}, "the README does not name every rule")

    def test_one_rule_paused_as_in_the_readme(self):
        out = self.changed('RULES[-1]["paused"] = True\nDELETED_RULES = []', "Table", "Manifests",
                           "Rollback.test_one_rule_paused")
        self.assertIs(out["groups"][0]["rules"][-1]["isPaused"], True)

    def test_all_rules_deleted(self):
        gen.DELETED_RULES, gen.RULES = [r["uid"] for r in gen.RULES], []
        self.assertEqual(gen.alerting(), {"apiVersion": 1, "deleteRules": [
            {"orgId": 1, "uid": r["uid"]} for r in RULES.values()]})


def manifest(name, kind="Deployment"):
    return next(d for d in yaml.safe_load_all((GRAFANA / name).read_text()) if d["kind"] == kind)


class Manifests(unittest.TestCase):
    def test_generated_files_are_up_to_date(self):
        for path, text in gen.render().items():
            with self.subTest(path.name):
                self.assertEqual(path.read_text(), text, "run python3 scripts/gen-llm-alerts.py")

    def test_configmap_holds_the_rules(self):
        cm = manifest("alerting-llm-configmap.yml", "ConfigMap")
        self.assertEqual((cm["metadata"]["name"], cm["metadata"]["namespace"]), ("grafana-alerting-llm", "monitoring"))
        self.assertEqual(json.loads(cm["data"]["llm-alerts.yaml"]), gen.alerting())

    def test_grafana_mounts_both_alert_configmaps(self):
        d = manifest("deployment.yml")["spec"]
        (volume,) = [v for v in d["template"]["spec"]["volumes"] if v["name"] == "alerting"]
        self.assertEqual([x["configMap"]["name"] for x in volume["projected"]["sources"]],
                         ["grafana-alerting", "grafana-alerting-llm"])
        self.assertEqual(d["strategy"], {"type": "Recreate"})

    def test_a_changed_file_restarts_its_pod(self):
        def sha(*names):
            return hashlib.sha256(b"".join((GRAFANA / n).read_bytes() for n in names)).hexdigest()
        for name, key, files in (
                ("deployment.yml", "checksum/alerting", ("alerting-configmap.yml", "alerting-llm-configmap.yml")),
                ("callmebot-relay.yml", "checksum/relay", ("callmebot-relay-configmap.yml",))):
            with self.subTest(name):
                annotations = manifest(name)["spec"]["template"]["metadata"]["annotations"]
                self.assertEqual(annotations[key], sha(*files), "run python3 scripts/gen-llm-alerts.py")


if __name__ == "__main__":
    unittest.main()
