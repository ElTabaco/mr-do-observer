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
    "read": 'llamacpp:prompt_tokens_total{job="llm-llamacpp"',
    "answers": 'up{job="llm-llamacpp"',
    # "unit" = the LLM service is active. A stopped one has the value 1 in the series of another state.
    "unit": 'node_systemd_unit_state{job="llm-node",name="llama-server.service",state="active"',
    "unit stopped": 'node_systemd_unit_state{job="llm-node",name="llama-server.service",state="inactive"',
    "strata unit": 'node_systemd_unit_state{job="llm-node",name="strata-server.service",state="active"',
    "test unit": 'node_systemd_unit_state{job="llm-node",name="llama-server-test.service",state="active"',
    **{f"{k} {slot}": f'llm_slot_{metric}{{job="llm-node",slot="{slot}"' for slot in (0, 1)
       for k, metric in (("busy", "processing"), ("context", "context_tokens"), ("decoded", "decoded_tokens"))},
    "boot": 'node_boot_time_seconds{job="llm-node"',
    # The on-server check. "errors kernel gpu" = the counter llm_check_errors_total of that check and kind.
    **{f"run {c}": f'llm_check_last_run_timestamp_seconds{{check="{c}",job="llm-node"'
       for c in ("serverlog", "kernel", "answer")},
    **{f"readable {c}": f'llm_check_read_ok{{check="{c}",job="llm-node"' for c in ("serverlog", "kernel")},
    "judged": 'llm_check_last_result_timestamp_seconds{check="answer",job="llm-node"',
    "failures": 'llm_check_failures_in_a_row{check="answer",job="llm-node"',
    **{f"errors {c} {k}": f'llm_check_errors_total{{check="{c}",job="llm-node",kind="{k}",source="journal"'
       for c in ("serverlog", "kernel") for k in ("error", "hang", "low-vram", "restart", "non-finite", "gpu")},
}
COUNTERS = ("tokens", "seconds", "read", "context 0", "context 1", "decoded 0", "decoded 1")
# A healthy, busy server: 80 tokens/s, one request at a time, in slot 0 of 2. COUNTERS: increase per 15 s.
HEALTHY = {"up": 1, "engine": 1, "model": 1, "router": None, "sleeping": 0, "written": "clock", "nvidia": 30 * GB,
           "amd": None, "tokens": 1200, "seconds": 15, "requests": 1, "boot": 0, "judged": "clock",
           "read": 100, "answers": 1, "unit": 1, "unit stopped": 0, "strata unit": None, "test unit": None,
           "busy 0": 1, "context 0": 1200, "decoded 0": 1200, "busy 1": 0, "context 1": 0, "decoded 1": 0,
           **{k: "clock" if k[:4] == "run " else int(k[:9] == "readable ") for k in SERIES
              if k.split()[0] in ("run", "readable", "failures", "errors")}}
NOTHING_MOVES = dict.fromkeys(COUNTERS, 0)                  # slot 0 stays busy
IDLE = {**NOTHING_MOVES, "requests": 0, "busy 0": 0}
AMD = {"nvidia": None, "amd": 30 * GB}
NO_GPU = {"nvidia": None}
CPU_SPEED = {"tokens": 135}                                 # 9 tokens/s
NO_METRICS = {"answers": 0, **dict.fromkeys(("tokens", "seconds", "requests", "read"))}
NO_SLOTS = dict.fromkeys(k for k in SERIES if k.split()[0] in ("busy", "context", "decoded"))
NO_ANSWER = {**NO_METRICS, **NO_SLOTS, "engine": 0, "model": None, "sleeping": None}
LOADING = {**NO_ANSWER, "nvidia": 0.3 * GB}
ENGINE_STOPPED = {**LOADING, "unit": 0, "unit stopped": 1}
STRATA = {"unit": 0, "strata unit": 1, "busy 1": None, "context 1": None, "decoded 1": None}      # one slot
# Strata is a front-end that starts the engine as a process of its own; /metrics always answers. Engine unloaded on
# purpose: /props says "sleeping". Engine dead, or not loaded yet: /props refuses (503). /slots is empty in both.
STRATA_UNLOADED = {**STRATA, **IDLE, **NO_SLOTS, "sleeping": 1, "nvidia": 0.3 * GB}
STRATA_NO_ENGINE = {**STRATA_UNLOADED, "engine": 0, "model": None, "sleeping": None}
# A llama-server router without a model of its own: /props answers, /metrics and /slots refuse (they want a model name).
ROUTER = {**NO_METRICS, **NO_SLOTS, "model": None, "router": 1, "nvidia": 0.3 * GB}


def server(name, *phases):
    """The series of one LLM server. A phase is (minutes, state): OFF, GAP, or the changes against HEALTHY.
    None = series missing. Timestamps: "clock" = written all the time, "frozen" = the file keeps the last value."""
    out = {}
    for key, metric in SERIES.items():
        parts, now, total, stamp, present = [], 0, 0, 0, False
        for minutes, state in phases:
            n = round(minutes * 4)
            if state == OFF:
                value = 0 if key in ("up", "answers") else None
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
                elif key in COUNTERS:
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


def promtool(series, checks, alerts=True):
    """Run promtool; checks = [(minute, PromQL, {series: value})]. Returns "" or promtool's failure report.
    alerts=False: only the PromQL of the checks, without the alert rules."""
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
            {"rule_files": ["rules.json"] * alerts, "evaluation_interval": "1m", "tests": [test]}))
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
        want = {(k if "{" in k else f'{{server="{k}"}}'): v for k, v in want.items()}
        self.assertEqual(promtool(series, [(minute, expr(name), want)], alerts=False), "")


class Healthy(Scenario):
    def test_busy_and_idle_servers_have_the_value_0_in_every_rule(self):
        series = {**server(ALPHA, (60, {})), **server(BETA, (60, {**AMD, **IDLE}))}
        for name in RULES:
            want = {ALPHA: 0, BETA: 0} if name != "LlmLogErrors" else {
                f'{{check="{c}",kind="{k}",server="{srv}"}}': 0 for srv in (ALPHA, BETA)
                for c in ("serverlog", "kernel") for k in ("error", "hang", "restart", "gpu")}
            with self.subTest(name):
                self.value(series, 45, name, want)
        self.firing(series, m1=[], m10=[], m59=[])

    def test_server_switched_off_has_no_value_and_no_alarm(self):
        series = server(ALPHA, (30, {}), (60, OFF))
        for name in RULES:
            with self.subTest(name):
                self.value(series, 60, name, {})
        self.firing(series, m31=[], m36=[], m89=[])

    def test_switched_on_again_with_the_old_file_still_there(self):
        # 10 h off; node-exporter serves the old file until the collector's first run, the model loads for 10 min.
        series = server(ALPHA, (30, {}), (600, OFF),
                        (1, {**LOADING, "engine": 1, "model": 1, "written": "frozen"}),
                        (10, LOADING), (30, {}))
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
                            ("router", ROUTER),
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
        state = {**dict.fromkeys(k for k, metric in SERIES.items() if 'job="llm-node"' in metric), "up": 0}
        self.firing(server(ALPHA, (30, {}), (30, state)), m40=[], m59=[])


class Hangs(Scenario):
    """The service runs, but answers nothing (15 min), or a request makes no progress (20 min: 5 min window + wait)."""

    def setUp(self):
        self.hangs = [alert("LlmHangs", ALPHA)]

    # ---- it fires --------------------------------------------------------------------------------
    def test_metrics_and_slots_mute_while_props_answers(self):
        # llama-server with a stuck main loop: /props does not need that loop.
        self.firing(server(ALPHA, (30, {}), (40, {**NO_METRICS, **NO_SLOTS}), (20, {})),
                    m44=[], m46=self.hangs, m69=self.hangs, m72=[])

    def test_nothing_answers(self):
        for engine, state in (("llama-server", {}), ("strata-server", STRATA)):
            with self.subTest(engine):
                self.firing(server(ALPHA, (30, state), (40, {**state, **NO_ANSWER})),
                            m44=[], m46=self.hangs, m69=self.hangs)

    def test_strata_engine_dead_or_loading_for_good_behind_a_front_end_that_answers(self):
        for name, state in (("nobody asks", {}), ("a request waits for the load", {"requests": 1})):
            with self.subTest(name):
                self.firing(server(ALPHA, (30, STRATA), (40, {**STRATA_NO_ENGINE, **state}), (20, STRATA)),
                            m44=[], m46=self.hangs, m69=self.hangs, m72=[])

    def test_request_that_never_ends_until_the_service_is_restarted(self):
        self.firing(server(ALPHA, (30, {}), (40, NOTHING_MOVES), (1, ENGINE_STOPPED), (20, IDLE)),
                    m49=[], m51=self.hangs, m69=self.hangs, m72=[], m90=[])

    def test_loading_that_never_ends(self):
        self.firing(server(ALPHA, (40, LOADING)), m14=[], m16=self.hangs, m39=self.hangs)

    def test_only_the_sick_one_of_several_servers_is_named(self):
        for name, state in (("no answer", NO_ANSWER), ("stuck", NOTHING_MOVES)):
            with self.subTest(name):
                self.firing({**server(ALPHA, (30, {}), (40, state)), **server(BETA, (70, {**AMD, **STRATA})),
                             **server(GAMMA, (70, IDLE))}, m44=[], m51=self.hangs, m69=self.hangs)

    def test_third_server_needs_only_its_label(self):
        series = {**server(ALPHA, (40, {})), **server(BETA, (40, {**AMD, **IDLE})), **server(GAMMA, (40, NO_ANSWER))}
        self.firing(series, m14=[], m16=[alert("LlmHangs", GAMMA)])

    def test_one_of_two_slots_hangs_and_nobody_uses_the_other(self):
        # Slot 1 hangs from minute 10; slot 0 works until minute 50.
        self.firing(server(ALPHA, (10, {}), (40, {"busy 1": 1, "requests": 2}),
                           (30, {**IDLE, "busy 1": 1, "requests": 1})), m49=[], m69=[], m72=self.hangs)

    # ---- it stays silent -------------------------------------------------------------------------
    def silent(self, *phases):
        """No alert of any rule, at any minute."""
        self.firing(server(ALPHA, *phases), **{f"m{m}": [] for m in range(1, int(sum(n for n, _ in phases)))})

    def test_idle(self):
        self.silent((60, IDLE))

    def test_off_while_busy_and_on_again_with_the_old_file(self):
        # node-exporter serves the old file ("slot busy") until the collector's first run, the model loads.
        old = {**NO_METRICS, "written": "frozen", "boot": 633 * 60, **{k: 0 for k in COUNTERS if k in NO_SLOTS}}
        self.silent((30, {}), (3, NOTHING_MOVES), (600, OFF), (1, old), (4, {**LOADING, "boot": 633 * 60}),
                    (30, {**IDLE, "boot": 633 * 60}))

    def test_scrape_gap_of_4_and_a_half_minutes(self):
        for gap in (OFF, GAP):
            for name, state in (("busy", {}), ("idle", IDLE), ("silent request of 16 min", NOTHING_MOVES)):
                with self.subTest(name, gap=gap):
                    self.silent((30, {}), (6, state), (4.5, gap), (5.5, state), (30, IDLE))

    def test_engine_restarted(self):
        self.silent((30, {}), (1, ENGINE_STOPPED), (2, LOADING), (30, {}))

    def test_service_stopped(self):
        for engine, state, stopped in (("llama-server", {}, ENGINE_STOPPED),
                                       ("strata-server", STRATA, {**STRATA, **LOADING, "strata unit": 0})):
            with self.subTest(engine):
                self.silent((30, state), (60, stopped))
                self.value(server(ALPHA, (30, state), (60, stopped)), 80, "LlmHangs", {ALPHA: 0})

    def test_service_stopped_for_a_test_with_another_one(self):
        self.silent((30, {}), (60, {**ENGINE_STOPPED, "test unit": 1}))

    def test_silent_request_of_19_minutes(self):
        # Strata shows nothing while a request runs. After an idle time the values stood still before it, too.
        for name, before in (("busy", {}), ("idle", IDLE)):
            with self.subTest(before=name):
                self.silent((30, before), (19, NOTHING_MOVES), (30, IDLE))

    def test_slot_that_waits_behind_a_long_prompt(self):
        # Slot 0 reads: only its context grows. Slot 1 waits.
        self.silent((10, {}), (60, {**NOTHING_MOVES, "context 0": 500, "busy 1": 1, "requests": 2}))

    def test_slot_that_writes_while_no_counter_moves(self):
        self.silent((10, {}), (60, {**NOTHING_MOVES, "decoded 0": 100}))

    def test_same_prompt_again_and_again(self):
        # Strata, always busy when seen: the context has the same length every time, the counter shows the answers.
        self.silent((10, {}), (60, {**NOTHING_MOVES, "tokens": 300, "seconds": 5}))

    def test_same_prompt_again_and_again_with_cancelled_answers(self):
        self.silent((10, {}), (60, {**NOTHING_MOVES, "read": 300}))

    def test_short_requests_with_pauses(self):
        self.silent(*[(1, NOTHING_MOVES), (2, IDLE)] * 20)

    def test_one_of_two_slots_hangs_while_the_other_works(self):
        self.silent((10, {}), (60, {"busy 1": 1, "requests": 2}))

    def test_collector_stopped_while_busy(self):
        # The file says "busy" for good, although the request ended long ago.
        self.firing(server(ALPHA, (30, {}), (60, {**IDLE, "busy 0": 1, "written": "frozen"})),
                    m34=[], m52=[alert("LlmMetricsStale", ALPHA)], m89=[alert("LlmMetricsStale", ALPHA)])

    def test_wrong_metrics_path(self):
        # The llama-server a Strata host goes back to: Prometheus still asks for Strata's path.
        self.silent((10, {}), (60, {**IDLE, **NO_METRICS}))

    def test_engine_without_slots(self):
        self.silent((60, NO_SLOTS))

    def test_loads_for_10_minutes(self):
        self.silent((10, LOADING), (30, IDLE))

    def test_strata_that_unloaded_its_idle_engine_and_loads_it_for_the_next_request(self):
        self.silent((30, STRATA), (60, STRATA_UNLOADED), (10, {**STRATA_NO_ENGINE, "requests": 1}), (30, STRATA))

    def test_strata_that_loads_its_dead_engine_again_for_10_minutes(self):
        self.silent((30, STRATA), (10, STRATA_NO_ENGINE), (30, STRATA))

    def test_strata_switched_off_with_a_dead_engine_and_on_again_with_the_old_file(self):
        boot = {"boot": 640 * 60}
        self.silent((30, STRATA), (10, STRATA_NO_ENGINE), (600, OFF),
                    (1, {**STRATA_NO_ENGINE, **NO_METRICS, **boot, "written": "frozen"}),
                    (4, {**STRATA, **LOADING, **boot}), (30, {**STRATA, **boot}))

    def test_collector_stopped_while_strata_loaded_its_engine(self):
        # The file says "no engine" for good, although the engine works again.
        stale = [alert("LlmMetricsStale", ALPHA)]
        self.firing(server(ALPHA, (30, STRATA), (2, STRATA_NO_ENGINE),
                           (60, {**STRATA_NO_ENGINE, "written": "frozen", "tokens": 1200, "seconds": 15})),
                    m36=[], m44=stale, m50=stale, m91=stale)

    def test_server_without_a_model(self):
        for name, state in (("router", ROUTER), ("sleeping", {**IDLE, "sleeping": 1, "nvidia": 0.3 * GB})):
            with self.subTest(name):
                self.silent((60, state))

    # A hang on the question of the check: WrongAnswers.test_engine_that_hangs_on_the_question (one alert, not two).


def log_error(server_name, check, kind):
    return alert("LlmLogErrors", server_name, check=check, kind=kind)


class LogErrors(Scenario):
    def test_every_kind_names_server_check_and_kind(self):
        for check, kind in (("serverlog", "error"), ("serverlog", "hang"), ("serverlog", "restart"), ("kernel", "gpu")):
            with self.subTest(kind):
                error = [log_error(ALPHA, check, kind)]
                self.firing(server(ALPHA, (30, {}), (90, {f"errors {check} {kind}": 1})),
                            m29=[], m31=error, m44=error, m46=error, m103=error, m107=[])

    def test_an_error_that_comes_back_is_one_alert(self):
        for every in (20, 40, 70):
            with self.subTest(every):
                series = server(ALPHA, (30, {}), *((every, {"errors serverlog hang": n}) for n in range(1, 7)))
                self.firing(series, m29=[], **{f"m{m}": [log_error(ALPHA, "serverlog", "hang")]
                                               for m in range(31, 30 + 6 * every, 3)})

    def test_two_servers_and_two_kinds_are_four_alerts_or_less(self):
        series = {**server(ALPHA, (30, {}), (30, {"errors kernel gpu": 2, "errors serverlog hang": 1})),
                  **server(BETA, (30, AMD), (30, {**AMD, "errors kernel gpu": 1}))}
        self.firing(series, m32=[log_error(ALPHA, "kernel", "gpu"), log_error(ALPHA, "serverlog", "hang"),
                                 log_error(BETA, "kernel", "gpu")])
        self.value(server(ALPHA, (30, {}), (30, {"errors kernel gpu": 2})), 32, "LlmLogErrors", {
            f'{{check="{c}",kind="{k}",server="{ALPHA}"}}': 2 * (k == "gpu" and c == "kernel")
            for c in ("serverlog", "kernel") for k in ("error", "hang", "restart", "gpu")})

    def test_old_values_after_a_power_off(self):
        old = {"errors kernel gpu": 3, "errors serverlog error": 7}
        self.firing(server(ALPHA, (60, old), (600, OFF), (60, old)), m58=[], m661=[], m665=[], m680=[], m719=[])

    def test_old_values_after_more_days_off_than_the_rule_looks_back(self):
        old = {"errors kernel gpu": 3}
        zero = {f'{{check="{c}",kind="{k}",server="{ALPHA}"}}': 0 for c in ("serverlog", "kernel")
                for k in ("error", "hang", "restart", "gpu")}
        self.value(server(ALPHA, (60, old), (8 * 1440, OFF), (60, old)), 11581, "LlmLogErrors", zero)

    def test_rise_hidden_by_a_gap(self):
        # The last sample before the gap is 3, the first one after it 4.
        for gap in (OFF, GAP):
            with self.subTest(gap):
                self.firing(server(ALPHA, (60, {"errors kernel gpu": 3}), (120, gap), (90, {"errors kernel gpu": 4})),
                            m59=[], m181=[log_error(ALPHA, "kernel", "gpu")], m194=[log_error(ALPHA, "kernel", "gpu")],
                            m257=[])

    def test_counter_reset(self):
        # The state was lost: 5 -> 0 is no error, the first new one after it is.
        self.firing(server(ALPHA, (60, {"errors kernel gpu": 5}), (60, {}), (60, {"errors kernel gpu": 1})),
                    m61=[], m75=[], m119=[], m121=[log_error(ALPHA, "kernel", "gpu")])
        self.firing(server(ALPHA, (60, {"errors kernel gpu": 5}), (5, {}), (60, {"errors kernel gpu": 1})),
                    m64=[], m66=[log_error(ALPHA, "kernel", "gpu")])

    def test_reset_and_new_error_within_a_gap(self):
        self.firing(server(ALPHA, (60, {"errors kernel gpu": 5}), (60, {}), (60, OFF), (60, {"errors kernel gpu": 1})),
                    m119=[], m181=[log_error(ALPHA, "kernel", "gpu")])

    def test_file_that_came_back(self):
        gone = {k: None for k in SERIES if k.split()[0] in ("run", "readable", "judged", "failures", "errors")}
        for name, minutes, count in (("same", 20, 5), ("same, short", 3, 5), ("an older copy", 20, 3),
                                     ("an older copy, short", 3, 3)):
            with self.subTest(name):
                end = 60 + minutes
                self.firing(server(ALPHA, (60, {"errors kernel gpu": 5}), (minutes, gone),
                                   (60, {"errors kernel gpu": count})),
                            **{f"m{end + x}": [] for x in (0, 1, 5, 14, 16, 40)})

    def test_first_file_after_the_installation(self):
        gone = {k: None for k in SERIES if k.split()[0] in ("run", "readable", "judged", "failures", "errors")}
        self.firing(server(ALPHA, (20, gone), (30, {}), (30, {"errors serverlog error": 1})),
                    m21=[], m35=[], m49=[], m51=[log_error(ALPHA, "serverlog", "error")])


class LowVram(Scenario):
    def test_low_vram_is_its_own_alert(self):
        low = [alert("LlmLowVram", ALPHA)]
        self.firing(server(ALPHA, (30, {}), (90, {"errors serverlog low-vram": 1})),
                    m29=[], m31=low, m46=low, m103=low, m107=[])

    def test_one_that_comes_back_is_one_alert(self):
        series = server(ALPHA, (30, {}), *((40, {"errors serverlog low-vram": n}) for n in range(1, 7)))
        self.firing(series, m29=[], **{f"m{m}": [alert("LlmLowVram", ALPHA)] for m in range(31, 270, 3)})

    def test_old_values_after_a_power_off(self):
        old = {"errors serverlog low-vram": 3}
        self.firing(server(ALPHA, (60, old), (600, OFF), (60, old)), m661=[], m719=[])


class NonFiniteLogits(Scenario):
    def test_third_one_within_24_hours(self):
        series = server(ALPHA, (60, {}), (600, {"errors serverlog non-finite": 1}),
                        (600, {"errors serverlog non-finite": 2}), (300, {"errors serverlog non-finite": 3}))
        self.firing(series, m1258=[], m1261=[alert("LlmNonFiniteLogits", ALPHA)],
                    m1499=[alert("LlmNonFiniteLogits", ALPHA)], m1502=[])

    def test_two_are_never_counted_as_three(self):
        # The window holds the two samples 4 and 6: increase() would extrapolate the rise of 2 to 3.
        series = server(ALPHA, (0.75, OFF), (0.25, {"errors serverlog non-finite": 4}),
                        (30, {"errors serverlog non-finite": 6}))
        self.firing(series, m1=[], m2=[], m20=[])

    def test_old_values_after_a_power_off(self):
        old = {"errors serverlog non-finite": 9}
        self.firing(server(ALPHA, (60, old), (3000, OFF), (60, old)), m3061=[], m3119=[])


class WrongAnswers(Scenario):
    def setUp(self):
        self.wrong = [alert("LlmWrongAnswers", ALPHA)]

    def test_second_failure_in_a_row(self):
        self.firing(server(ALPHA, (30, {}), (5, {"failures": 1}), (30, {"failures": 2}), (30, {})),
                    m34=[], m36=self.wrong, m64=self.wrong, m66=[])

    def test_question_skipped_while_the_server_is_busy(self):
        # Nothing new was judged: the last result still counts.
        self.firing(server(ALPHA, (10, {"failures": 2}), (180, {"failures": 2, "judged": "frozen"})), m189=self.wrong)

    def test_one_question_a_day(self):
        # The check runs every 5 min, but asks rarely. Good answers a day old raise nothing; after a bad one it asks
        # again in the next run. The same when no question was judged yet.
        day = {"judged": "frozen"}
        self.firing(server(ALPHA, (10, {}), (1450, day), (5, {"failures": 1}), (600, {**day, "failures": 2}), (30, {})),
                    m1459=[], m1464=[], m1466=self.wrong, m2064=self.wrong, m2066=[])
        self.firing(server(ALPHA, (1600, {"judged": None})), m100=[], m1599=[])

    def test_repaired_by_a_restart_of_the_engine(self):
        # The check asks again when the server was quiet for 10 min. Until then the alert stays on: the text says so.
        after = {**IDLE, "failures": 2, "judged": "frozen"}
        self.firing(server(ALPHA, (60, {"failures": 2}), (2, {**ENGINE_STOPPED, **after}), (13, after), (30, IDLE)),
                    m59=self.wrong, m61=self.wrong, m74=self.wrong, m76=[], m104=[])
        self.assertIn("10 quiet minutes", RULES["LlmWrongAnswers"]["annotations"]["description"])

    def test_engine_that_hangs_on_the_question(self):
        # The first time limit counts 1, the next run finds the engine still busy with it and counts 2.
        hangs = {**NOTHING_MOVES, "judged": "frozen"}
        self.firing(server(ALPHA, (30, IDLE), (5, {**hangs, "failures": 1}), (90, {**hangs, "failures": 2})),
                    m34=[], m36=self.wrong, m124=self.wrong)

    def test_old_value_after_a_power_off(self):
        # On again: first the old file, then runs without a judged question (the model loads), then a right answer.
        on = {"failures": 2, "judged": "frozen", "boot": 660 * 60}
        self.firing(server(ALPHA, (60, {"failures": 2}), (600, OFF), (3, {**on, "run answer": "frozen"}), (10, on),
                           (30, {"boot": 660 * 60})), m59=self.wrong, m661=[], m662=[], m664=[], m672=[], m690=[])

    def test_still_wrong_after_a_reboot(self):
        self.firing(server(ALPHA, (60, {"failures": 2}), (3, OFF), (30, {"failures": 3, "boot": 62 * 60})),
                    m64=self.wrong, m90=self.wrong)

    def test_check_stopped(self):
        # After 30 min the old result proves nothing any more; LlmCheckNotRunning takes over.
        stopped = dict.fromkeys(("run serverlog", "run kernel", "run answer", "judged"), "frozen")
        self.firing(server(ALPHA, (30, {"failures": 2}), (90, {"failures": 2, **stopped})),
                    m58=self.wrong, m61=[], m92=[alert("LlmCheckNotRunning", ALPHA)])


class CheckNotRunning(Scenario):
    gone = {k: None for k in SERIES if k.split()[0] in ("run", "readable", "judged", "failures", "errors")}

    def setUp(self):
        self.missing = [alert("LlmCheckNotRunning", ALPHA)]

    def test_never_installed(self):
        self.firing({**server(ALPHA, (60, self.gone)), **server(BETA, (60, AMD))}, m29=[], m31=self.missing)

    def test_one_part_stopped(self):
        # 30 min until the last run counts as old, then 30 min of waiting.
        for part in ("serverlog", "kernel", "answer"):
            with self.subTest(part):
                self.firing(server(ALPHA, (30, {}), (90, {f"run {part}": "frozen"})), m89=[], m92=self.missing)

    def test_log_not_readable(self):
        for part in ("serverlog", "kernel"):
            with self.subTest(part):
                self.firing(server(ALPHA, (30, {}), (60, {f"readable {part}": 0})), m59=[], m61=self.missing)

    def test_a_part_of_a_log_was_lost(self):
        # The check says so for an hour, although it runs and reads again: the text has to name this.
        self.firing(server(ALPHA, (30, {}), (60, {"readable serverlog": 0}), (30, {})),
                    m59=[], m61=self.missing, m89=self.missing, m92=[])
        self.assertIn("lost in the last hour", RULES["LlmCheckNotRunning"]["annotations"]["description"])

    def test_one_log_check_is_missing(self):
        self.firing(server(ALPHA, (60, {"run kernel": None, "readable kernel": None})), m31=self.missing)

    def test_no_answer_part(self):
        # A server may run the log checks only.
        self.firing(server(ALPHA, (90, {"run answer": None, "judged": None, "failures": None})), m89=[])

    def test_engine_stopped(self):
        self.firing(server(ALPHA, (90, {**ENGINE_STOPPED, **self.gone})), m89=[])

    def test_switched_on_after_a_long_time(self):
        old = dict.fromkeys(("run serverlog", "run kernel", "run answer", "judged"), "frozen")
        self.firing(server(ALPHA, (30, {}), (600, OFF), (3, {**old, "boot": 630 * 60}), (60, {"boot": 630 * 60})),
                    m631=[], m634=[], m665=[], m690=[])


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

    def test_log_errors_name_the_check_and_the_kind(self):
        summary = RULES["LlmLogErrors"]["annotations"]["summary"]
        self.assertIn("{{ .Labels.check }}", summary)
        self.assertIn("{{ .Labels.kind }}", summary)

    def test_hangs_says_what_to_do_and_what_can_look_the_same(self):
        r = RULES["LlmHangs"]
        self.assertEqual((r["uid"], r["for"], r["labels"]["severity"], "keepFiringFor" in r),
                         ("llm-hangs", "15m", "critical", False))
        # The two services exclude each other: starting llama-server on a Strata host stops the engine that is wanted.
        for words in ("restart the active service: strata-server if it is active, otherwise llama-server",
                      "over 20 min"):
            self.assertIn(words, r["annotations"]["description"])
        self.assertIn("its engine does not answer, or a request makes no progress", r["annotations"]["summary"])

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
