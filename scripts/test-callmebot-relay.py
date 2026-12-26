#!/usr/bin/env python3
"""Test the CallMeBot relay (relay.py inside kubernetes/grafana/callmebot-relay-configmap.yml) against a stand-in.

The relay runs as its own process, exactly as in the pod, with real HTTP on both sides: this script posts what
Grafana posts, and a local server plays CallMeBot. Nothing leaves the machine. When Grafana posts comes from a model
of it in some tests, see told().

Run: python3 scripts/test-callmebot-relay.py [-v]     (needs PyYAML; about 90 s, two tests wait for real timeouts)
"""
import html
import itertools
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import yaml

CONFIGMAP = Path(__file__).resolve().parent.parent / "kubernetes" / "grafana" / "callmebot-relay-configmap.yml"
GRAFANA_TIMEOUT = 30        # s, after that Grafana drops the webhook call
KEY = "not-a-real-key"
NUMBER = "00000000"

# What CallMeBot answers: it repeats the message, so the words of the alert are in every answer.
ECHO = "<p><b>Message to:</b> +00000000<p><b>Text to send:</b> {text}<p>"
QUEUED = "<b>Message queued.</b> You will receive it in a few seconds."

# Starts relay.py with a clock that goes ahead of the real one by the seconds in the file "clock".
RUN = """import pathlib, runpy, time
real, ahead = time.monotonic, pathlib.Path(__file__).with_name("clock")
time.monotonic = lambda: real() + float(ahead.read_text())
runpy.run_path(str(ahead.with_name("relay.py")), run_name="__main__")
"""


class CallMeBot(BaseHTTPRequestHandler):
    """Stand-in: the path of the URL template selects the behaviour."""
    calls = []              # (time, path, text)
    took = []               # (path, text) of the calls that were answered with "queued"
    down = set()            # paths that answer with HTTP 500 now
    answers = {
        "/ok": (200, ECHO + QUEUED),
        "/ok2": (200, ECHO + QUEUED),
        "/invalid": (200, ECHO + "<b>APIKey is invalid.</b>"),
        "/error": (200, "ERROR: something went wrong"),
        "/not-allowed": (200, "Two calls within 65 seconds not allowed"),
        "/not-authorised": (200, "You are Not Authorised to use this API"),
        "/http-500": (500, "oops"),
        "/http-203": (203, "no known words"),
        "/unknown": (200, "<p>Too many messages to +00 000-000 (user %2B{number}, key {key} = {quoted_key}). "
                          "<b>Your message was not sent.</b> {long}"),
        "/glued": (200, "Call of keyabcdefghx by id{number}x noted"),
        "/encoded": (200, "<p>Text to send: {quoted}<p>" + QUEUED),
    }

    def do_GET(self):
        url = urllib.parse.urlsplit(self.path)
        text = urllib.parse.parse_qs(url.query).get("text", [""])[0]
        self.calls.append((time.monotonic(), url.path, text))
        if url.path == "/silent":                           # takes the call and never answers
            time.sleep(60)
            return
        if url.path.startswith("/to-"):                     # sends the caller to another kind of address
            self.send_response(302)
            self.send_header("Location", f"{url.path[4:]}://127.0.0.1:1/{KEY}?{url.query}")
            self.end_headers()
            return
        if url.path == "/drip":                             # answers one byte per second
            self.send_response(200)
            self.end_headers()
            try:
                for _ in range(60):
                    self.wfile.write(b".")
                    time.sleep(1)
            except OSError:
                pass
            return
        status, body = self.answers["/http-500" if url.path in self.down else url.path]
        if QUEUED in body:
            self.took.append((url.path, text))
        self.send_response(status)
        self.end_headers()
        self.wfile.write(body.format(
            text=html.escape(text).replace("\n", "<br>"), quoted=urllib.parse.quote(text), key=KEY,
            quoted_key=KEY.replace("-", "%2D"), number=NUMBER, long="word " * 99).encode())

    def log_message(self, *args):
        pass


def alert(server="mr-alpha-server", **changes):
    return {"status": "firing", "labels": {"alertname": "LlmLogErrors", "severity": "critical"},
            "annotations": {"summary": f"{server}: new 'error' lines & more", "description":
                            "invalid, not allowed, not authorised: only words of the message"}, **changes}


def group_payload(*alerts):
    """What Grafana posts for one group of alerts (the parts that the relay reads)."""
    return {"status": "firing" if any(a["status"] == "firing" for a in alerts) else "resolved", "alerts": alerts}


def grafana_payload(**changes):
    return group_payload(alert(**changes))


class Relay(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.bot = ThreadingHTTPServer(("127.0.0.1", 0), CallMeBot)
        cls.bot.daemon_threads = True
        threading.Thread(target=cls.bot.serve_forever, daemon=True).start()
        cls.tmp = tempfile.TemporaryDirectory()
        cls.code = yaml.safe_load(CONFIGMAP.read_text())["data"]["relay.py"]
        Path(cls.tmp.name, "run.py").write_text(RUN)

    @classmethod
    def tearDownClass(cls):
        cls.bot.shutdown()
        cls.bot.server_close()
        cls.tmp.cleanup()

    def relay(self, *targets, **values):
        """(Re)start the relay with these targets (paths of the stand-in, or whole URL templates).
        values = other numbers for constants of relay.py, for example PAUSE=0."""
        self.doCleanups()
        with socket.socket() as free:                       # the pod's port 8080 may be taken here
            free.bind(("127.0.0.1", 0))
            self.port = free.getsockname()[1]
        code, n = re.subn(r'\("0\.0\.0\.0", 8080\)', f'("127.0.0.1", {self.port})', self.code)
        self.assertEqual(n, 1, "listen address not found in relay.py")
        for name, value in values.items():
            code, n = re.subn(rf"(?m)^{name} = .*$", f"{name} = {value}", code)
            self.assertEqual(n, 1, f"{name} not found in relay.py")
        Path(self.tmp.name, "relay.py").write_text(code)
        self.clock(0)
        CallMeBot.down = set()
        base = f"http://127.0.0.1:{self.bot.server_port}"
        urls = [t if t[:1] != "/" else f"{base}{t}?phone=%2B00000000&text={{text}}&apikey={KEY}" for t in targets]
        log = open(Path(self.tmp.name, "log"), "w+")
        p = subprocess.Popen([sys.executable, "-u", Path(self.tmp.name, "run.py")], stdout=log,
                             stderr=subprocess.STDOUT, env={**os.environ, "CALLMEBOT_URLS": "\n".join(urls)})
        self.addCleanup(log.close)
        self.addCleanup(p.wait)
        self.addCleanup(p.kill)
        self.log = log
        end = time.monotonic() + 30
        while True:
            time.sleep(0.05)
            self.assertTrue(p.poll() is None and time.monotonic() < end, f"relay.py did not start: {self.log_text()}")
            try:
                socket.create_connection(("127.0.0.1", self.port), 1).close()
                break
            except OSError:
                pass
        CallMeBot.calls.clear()

    def post(self, payload):
        """(HTTP status, seconds) of one webhook call, with Grafana's time limit."""
        req = urllib.request.Request(f"http://127.0.0.1:{self.port}/alert", json.dumps(payload).encode())
        t0 = time.monotonic()
        try:
            with urllib.request.urlopen(req, timeout=GRAFANA_TIMEOUT) as r:
                status = r.status
        except urllib.error.HTTPError as exc:
            status = exc.code
            exc.close()
        return status, time.monotonic() - t0

    def clock(self, minutes):
        """Set the relay's clock so many minutes ahead of the real one."""
        new = Path(self.tmp.name, "clock.new")
        new.write_text(str(minutes * 60))
        new.replace(new.with_name("clock"))

    def log_text(self):
        self.log.seek(0)
        return self.log.read()

    def test_firing_alert_arrives_as_text(self):
        self.relay("/ok")
        status, _ = self.post(grafana_payload())
        self.assertEqual(status, 200)
        self.assertEqual([(p, t) for _, p, t in CallMeBot.calls], [(
            "/ok", "FIRING [critical] LlmLogErrors: mr-alpha-server: new 'error' lines & more | "
                   "invalid, not allowed, not authorised: only words of the message")])

    def test_resolved_alert_arrives_without_the_instructions(self):
        self.relay("/ok")
        self.assertEqual(self.post(grafana_payload(status="resolved"))[0], 200)
        self.assertEqual(CallMeBot.calls[0][2],
                         "RESOLVED [critical] LlmLogErrors: mr-alpha-server: new 'error' lines & more")

    def test_refusals_with_http_200_and_other_codes_count_as_failed(self):
        for path in ("/invalid", "/error", "/not-allowed", "/not-authorised", "/http-500", "/http-203"):
            with self.subTest(path):
                self.relay(path)
                self.assertEqual(self.post(grafana_payload())[0], 502)

    def test_one_target_that_took_the_message_is_enough(self):
        # With 502 Grafana would post again to all: the good target would get the same message every 5 min.
        for targets, status, missing in ((("/ok", "/invalid"), 200, "[1]"), (("/invalid", "/ok"), 200, "[0]"),
                                         (("/invalid", "/http-500"), 502, "[0, 1]")):
            with self.subTest(targets):
                self.relay(*targets, PAUSE=0)
                self.assertEqual(self.post(grafana_payload())[0], status)
                self.assertIn(f"not delivered to target(s) {missing}\n", self.log_text())
        self.relay()
        self.assertEqual(self.post(grafana_payload())[0], 502, "no target at all")

    def test_every_post_goes_to_every_target(self):
        self.relay("/ok", "/invalid", PAUSE=0)
        for _ in range(3):
            CallMeBot.calls.clear()
            self.assertEqual(self.post(grafana_payload())[0], 200)
            self.assertEqual(sorted(p for _, p, _ in CallMeBot.calls), ["/invalid", "/ok"])

    def test_no_pause_after_the_last_target(self):
        self.relay("/ok")
        self.assertLess(self.post(grafana_payload())[1], 2)

    def test_pause_between_two_targets(self):
        self.relay("/ok", "/ok")
        self.assertEqual(self.post(grafana_payload())[0], 200)
        first, second = [t for t, _, _ in CallMeBot.calls]
        self.assertGreaterEqual(second - first, 2.5)

    def test_grafana_gets_an_answer_in_time_when_two_targets_hang(self):
        self.relay("/silent", "/drip", "/ok")
        status, seconds = self.post(grafana_payload())
        self.assertEqual(status, 200)
        self.assertLess(seconds, 26)
        self.assertEqual([p for _, p, _ in CallMeBot.calls], ["/silent", "/drip", "/ok"])
        self.assertIn("not delivered to target(s) [0, 1]\n", self.log_text())

    def test_the_time_limit_holds_for_any_number_of_targets(self):
        self.relay(*["/drip"] * 9, PAUSE=1, DEADLINE=3)
        status, seconds = self.post(grafana_payload())
        self.assertEqual(status, 502)
        self.assertLess(seconds, 4)

    def test_one_hanging_target_gets_20_seconds(self):
        self.relay("/silent")
        status, seconds = self.post(grafana_payload())
        self.assertEqual(status, 502)
        self.assertTrue(19 < seconds < 22, seconds)

    def test_the_key_never_reaches_the_log(self):
        query = f"?phone=%2B{NUMBER}&text={{text}}&apikey={KEY}"
        base = f"127.0.0.1:{self.bot.server_port}"
        for name, target, logged in (
                ("template without http", f"api.example/send{query}", "ValueError"),
                ("blank in the template", f"http://127.0.0.1:1/a b{query}", "InvalidURL"),
                ("key in the host name", f"http://127.0.0.1:1&apikey={KEY}/send?text={{text}}", "InvalidURL"),
                ("key in a broken host name", f"http://{KEY}\u2100.example/send{query}", "ValueError"),
                ("key as password", f"http://user:{KEY}@{base}/ok{query}", "gaierror"),
                ("nobody answers", f"http://127.0.0.1:1/{query}", "target 0: ConnectionRefusedError 111\n"),
                ("HTTP error", "/http-500", "target 0: HTTPError 500\n"),
                ("sent to an app", "/to-whatsapp", "HTTPError 302"),
                ("sent to ftp", "/to-ftp", "URLError"),
                ("sent to a file", "/to-file", "HTTPError 302"),
                ("sent to a dead address", "/to-http", "ConnectionRefusedError 111")):
            with self.subTest(name):
                self.relay(target)
                self.assertEqual(self.post(grafana_payload())[0], 502)
                self.assertIn(logged, self.log_text())
                self.assertIn("not delivered to target(s) [0]", self.log_text())
                for secret in (KEY, NUMBER, "Traceback", "://", "127.0.0.1"):
                    self.assertNotIn(secret, self.log_text())

    def test_an_answer_in_unknown_words_is_logged_without_key_and_number(self):
        self.relay("/unknown")
        self.assertEqual(self.post(grafana_payload())[0], 200)
        (line,) = [ln for ln in self.log_text().splitlines() if "HTTP 200" in ln]
        said = line.partition("HTTP 200 ok, but in unknown words: ")[2]
        self.assertEqual(said, "too many messages to # # # user # key # # your message was not sent word word wo")

    def test_a_key_of_letters_that_is_glued_to_other_letters_is_not_logged(self):
        self.relay(f"http://127.0.0.1:{self.bot.server_port}/glued?phone=%2B{NUMBER}&text={{text}}&apikey=abcdefgh")
        self.assertEqual(self.post(grafana_payload())[0], 200)
        self.assertIn("in unknown words: call of key#x by id#x noted\n", self.log_text())

    def test_a_known_answer_is_only_ok(self):
        # Also when the message comes back URL-encoded: its words "error" and "invalid" are no refusal.
        for path in ("/ok", "/encoded"):
            with self.subTest(path):
                self.relay(path)
                self.assertEqual(self.post(grafana_payload())[0], 200)
                self.assertRegex(self.log_text(), r"HTTP 200 ok\n")

    # ---- Several alerts in one message
    def message(self, *alerts):
        CallMeBot.calls.clear()
        self.assertEqual(self.post(group_payload(*alerts))[0], 200)
        return CallMeBot.calls[0][2]

    def test_the_same_instructions_come_only_once(self):
        self.relay("/ok")
        how = {"annotations": {"summary": "s", "description": "Restart it."}}
        self.assertEqual(self.message(alert("a", **how), alert("b", **how), alert("c", annotations={
            "summary": "t", "description": "Call somebody."})).splitlines(), [
            "FIRING [critical] LlmLogErrors: s | Restart it.", "FIRING [critical] LlmLogErrors: s",
            "FIRING [critical] LlmLogErrors: t | Call somebody."])

    def test_the_message_says_how_many_alerts_it_does_not_show(self):
        # 1 to 12 alerts, with short and long instructions, the same ones or different ones.
        self.relay("/ok")
        for same, size, count in itertools.product((True, False), range(0, 300, 10), (1, 4, 5, 6, 12)):
            with self.subTest(same=same, size=size, count=count):
                lines = self.message(*(alert(annotations={
                    "summary": f"mr-{n}-server: " + 90 * "s", "description": ("d" if same else chr(97 + n)) * size})
                    for n in range(count))).splitlines()
                self.assertLessEqual(len("\n".join(lines)), 900)
                more = re.fullmatch(r"\.\.\. and (\d+) more not shown", lines[-1])
                shown = lines[:-1] if more else lines
                self.assertEqual(len(shown) + (int(more[1]) if more else 0), count)
                for n, line in enumerate(shown):            # whole lines only
                    self.assertRegex(line, rf"mr-{n}-server: s{{90}}( \| (.)\2{{{size - 1}}})?$" if size else "s{90}$")
                if size < 200 and (same or size < 40):
                    self.assertEqual(len(shown), min(count, 5))

    def test_one_very_long_alert_does_not_hide_the_number_of_the_others(self):
        self.relay("/ok")
        long = alert(annotations={"summary": 2000 * "x"})
        self.assertEqual(len(self.message(long)), 900)
        text = self.message(long, alert("b"), alert("c"))
        self.assertEqual((len(text), text[-26:]), (900, "x\n... and 2 more not shown"))

    # ---- Which messages arrive in the end, when CallMeBot fails for a time or one target fails for good
    def told(self, *incidents, targets=("/ok",), down=None, minutes=300):
        """{target: [(minute, FIRING or RESOLVED)]}: every message that a target took while Grafana sent one alert.
        incidents = (from, to minute) of the alert, down = {target: (from, to minute)} of an outage.

        This is a model of Grafana, no Grafana. It follows aggrGroup.flush() (dispatch/dispatch.go) and
        DedupStage.needsUpdate() (notify/notify.go) of github.com/grafana/prometheus-alertmanager at 18275ca76b0c, the
        version in the go.mod of Grafana 13.1.0, for a group with one alert: the first post 30 s after the start, then a
        look every 5 min, and a new post when the last one failed, when the state is another one than in the last post
        that was answered with 200, or after 4 h. RESOLVED is posted only after such a FIRING.
        The clock of the relay goes with it: a relay that remembers earlier posts would show that here."""
        self.relay(*targets, PAUSE=0)
        out = {target: [] for target in targets}
        said, look = None, None                 # (state, minute) of the last post with 200 | minute of the next look
        for minute in (half / 2 for half in range(2 * minutes)):
            state = "FIRING" if any(a <= minute < b for a, b in incidents) else "RESOLVED"
            if look is None and state == "FIRING":
                look = minute + 0.5
            if minute != look:
                continue
            if said is None:
                news = state == "FIRING"
            else:
                news = state != said[0] or state == "FIRING" and minute - said[1] > 240
            look = minute + 5
            if news:
                self.clock(minute)
                CallMeBot.took.clear()
                CallMeBot.down = {t for t, (a, b) in (down or {}).items() if a <= minute < b}
                status, _ = self.post(grafana_payload(status=state.lower()))
                for target, text in CallMeBot.took:
                    self.assertEqual(text.split()[0], state)
                    out[target].append((minute, state))
                if status != 200:
                    continue
                said = state, minute
            if state == "RESOLVED":
                look = None                     # the group is empty now
        return out

    def test_one_target_works_again_after_45_minutes(self):
        self.assertEqual(self.told((0, 78), down={"/ok": (0, 45)}), {"/ok": [(45.5, "FIRING"), (80.5, "RESOLVED")]})

    def test_the_second_incident_after_an_outage_that_hid_the_first_one(self):
        # Nobody took the FIRING of the first one, so Grafana posts no RESOLVED between them.
        self.assertEqual(self.told((0, 144), (155, 195), down={"/ok": (0, 146)}),
                         {"/ok": [(155.5, "FIRING"), (195.5, "RESOLVED")]})
        self.assertEqual(self.told((0, 25), (32, 38), down={"/ok": (0, 30)}),
                         {"/ok": [(32.5, "FIRING"), (42.5, "RESOLVED")]})

    def test_resolved_is_tried_again_until_it_arrives(self):
        self.assertEqual(self.told((0, 20), down={"/ok": (15, 33)}), {"/ok": [(0.5, "FIRING"), (35.5, "RESOLVED")]})

    def test_one_of_two_targets_refuses_for_good(self):
        # The other one gets everything, and everything once.
        for targets in (("/ok", "/invalid"), ("/invalid", "/ok")):
            with self.subTest(targets):
                self.assertEqual(self.told((0, 20), (60, 200), targets=targets), {"/invalid": [], "/ok": [
                    (0.5, "FIRING"), (20.5, "RESOLVED"), (60.5, "FIRING"), (200.5, "RESOLVED")]})

    def test_a_target_misses_only_the_message_that_came_while_it_failed(self):
        self.assertEqual(self.told((0, 20), (60, 90), targets=("/ok", "/ok2"), down={"/ok2": (0, 1)}), {
            "/ok": [(0.5, "FIRING"), (20.5, "RESOLVED"), (60.5, "FIRING"), (90.5, "RESOLVED")],
            "/ok2": [(20.5, "RESOLVED"), (60.5, "FIRING"), (90.5, "RESOLVED")]})

    def test_an_alert_that_goes_on_is_repeated_after_4_hours(self):
        self.assertEqual(self.told((0, 280), targets=("/ok", "/invalid"))["/ok"],
                         [(0.5, "FIRING"), (245.5, "FIRING"), (280.5, "RESOLVED")])


if __name__ == "__main__":
    unittest.main()
