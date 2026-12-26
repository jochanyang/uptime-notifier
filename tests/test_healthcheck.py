"""Tests for scripts/healthcheck.py. Run: python3 -m unittest discover -s tests"""

import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest import mock

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "scripts"))
import healthcheck as hc  # noqa: E402


class Handler(BaseHTTPRequestHandler):
    last_request: dict = {}
    flaky_calls = 0
    flaky503_calls = 0
    fail_counts: dict[str, int] = {}

    def log_message(self, *args):
        pass

    def _record(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length).decode() if length else ""
        Handler.last_request = {
            "method": self.command,
            "path": self.path,
            "headers": dict(self.headers),
            "body": body,
        }

    def _respond(self):
        self._record()
        if self.path in Handler.fail_counts:
            if Handler.fail_counts[self.path] > 0:
                Handler.fail_counts[self.path] -= 1
                self.send_response(503)
                self.end_headers()
                return
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(b'{"status":"ok"}')
            return
        if self.path.startswith("/ratelimit") or (self.path.startswith("/flaky429") and Handler.flaky_calls == 0):
            if self.path.startswith("/flaky429"):
                Handler.flaky_calls += 1
            self.send_response(429)
            self.send_header("Retry-After", "1")
            self.end_headers()
            return
        if self.path.startswith("/flaky503"):
            Handler.flaky503_calls += 1
            if Handler.flaky503_calls == 1:
                self.send_response(503)
                self.end_headers()
                return
        if self.path.startswith("/fail"):
            code, text = 503, "down"
        elif self.path.startswith("/gateway"):
            code, text = 502, "bad gateway"
        elif self.path.startswith("/unauthorized"):
            code, text = 401, "unauthorized"
        elif self.path.startswith("/forbidden"):
            code, text = 403, "forbidden"
        elif self.path.startswith("/redirect"):
            self.send_response(302)
            self.send_header("Location", "/ok")
            self.end_headers()
            return
        else:
            code, text = 200, '{"status":"ok"}'
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(text.encode())

    do_GET = do_POST = do_HEAD = _respond


class Base(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        cls.base = f"http://127.0.0.1:{cls.server.server_address[1]}"
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()

    def setUp(self):
        # Keep the daily summary out of unrelated tests (it depends on the wall clock).
        patcher = mock.patch.dict(os.environ, {"SUMMARY_HOURS": "off"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def targets(self, items, defaults=None):
        cfg = {"defaults": {"retries": 0, "retry_delay": 0, "confirm_delay": 0, **(defaults or {})}, "targets": items}
        return hc.load_targets(json.dumps(cfg), "secret")


class ConfigTests(Base):
    def test_list_form_and_defaults(self):
        ts = hc.load_targets(json.dumps([{"name": "a", "url": "https://example.com"}]), "")
        self.assertEqual(ts[0].method, "GET")
        self.assertEqual(ts[0].retries, 1)

    def test_status_spec(self):
        self.assertEqual(hc.parse_status_spec(["2xx", 404, "300-302"]), [(200, 299), (404, 404), (300, 302)])
        with self.assertRaises(hc.ConfigError):
            hc.parse_status_spec("abc")

    def test_invalid(self):
        bad = [
            [{"name": "a"}],
            [{"name": "a", "url": "ftp://x"}],
            [{"name": "a", "url": "https://x.io", "method": "GET", "json": {}}],
            [{"name": "a", "url": "https://x.io", "method": "HEAD", "expected_body_contains": "x"}],
            [{"name": "a", "url": "https://x.io"}, {"name": "a", "url": "https://y.io"}],
            [{"name": "a", "url": "https://x.io", "method": "TRACE"}],
        ]
        for cfg in bad:
            with self.assertRaises(hc.ConfigError, msg=cfg):
                hc.load_targets(json.dumps(cfg), "")
        with self.assertRaises(hc.ConfigError):
            hc.load_targets("{not json", "")

    def test_disabled_skipped(self):
        ts = hc.load_targets(json.dumps([
            {"name": "a", "url": "https://x.io", "enabled": False},
            {"name": "b", "url": "https://y.io"},
        ]), "")
        self.assertEqual([t.name for t in ts], ["b"])


class CheckTests(Base):
    def test_get_with_params_and_headers(self):
        t = self.targets([{"name": "g", "url": self.base + "/ok?a=1", "params": {"b": "2", "c": ["x", "y"]},
                           "headers": {"X-Token": "abcd"}, "expected_body_contains": "ok"}])[0]
        r = hc.check(t, "ua")
        self.assertTrue(r.ok, r.error)
        self.assertEqual(Handler.last_request["path"], "/ok?a=1&b=2&c=x&c=y")
        self.assertEqual(Handler.last_request["headers"]["X-Token"], "abcd")

    def test_head(self):
        t = self.targets([{"name": "h", "url": self.base + "/ok", "method": "HEAD"}])[0]
        r = hc.check(t, "ua")
        self.assertTrue(r.ok)
        self.assertEqual(Handler.last_request["method"], "HEAD")

    def test_post_json_and_form(self):
        t = self.targets([{"name": "p", "url": self.base + "/ok", "method": "POST", "json": {"k": "v"}}])[0]
        self.assertTrue(hc.check(t, "ua").ok)
        self.assertEqual(json.loads(Handler.last_request["body"]), {"k": "v"})
        self.assertEqual(Handler.last_request["headers"]["Content-Type"], "application/json")

        t = self.targets([{"name": "f", "url": self.base + "/ok", "method": "POST", "form": {"a": "1"}}])[0]
        self.assertTrue(hc.check(t, "ua").ok)
        self.assertEqual(Handler.last_request["body"], "a=1")

    def test_failures(self):
        t = self.targets([{"name": "f", "url": self.base + "/fail"}])[0]
        r = hc.check(t, "ua")
        self.assertFalse(r.ok)
        self.assertEqual(r.status, 503)

        t = self.targets([{"name": "f", "url": self.base + "/fail", "expected_status": [503]}])[0]
        self.assertTrue(hc.check(t, "ua").ok)

        t = self.targets([{"name": "k", "url": self.base + "/ok", "expected_body_contains": "nope"}])[0]
        self.assertFalse(hc.check(t, "ua").ok)

        t = self.targets([{"name": "c", "url": "http://127.0.0.1:1/", "timeout": 2}])[0]
        r = hc.check(t, "ua")
        self.assertFalse(r.ok)
        self.assertIsNone(r.status)

    def test_auth_status_counts_as_up_by_default(self):
        for path, code in (("/unauthorized", 401), ("/forbidden", 403)):
            t = self.targets([{"name": f"auth-{code}", "url": self.base + path, "retries": 2}])[0]
            r = hc.check(t, "ua")
            self.assertTrue(r.ok, f"HTTP {code} should be treated as up by default")
            self.assertEqual((r.status, r.attempts), (code, 1))

            strict = self.targets([{"name": f"strict-{code}", "url": self.base + path, "expected_status": [200]}])[0]
            r_strict = hc.check(strict, "ua")
            self.assertFalse(r_strict.ok)
            self.assertEqual(r_strict.status, code)

    def test_retries(self):
        t = self.targets([{"name": "f", "url": self.base + "/fail", "retries": 2}])[0]
        self.assertEqual(hc.check(t, "ua").attempts, 3)

    def test_redirects(self):
        t = self.targets([{"name": "r", "url": self.base + "/redirect", "expected_status": [200]}])[0]
        self.assertTrue(hc.check(t, "ua").ok)
        t = self.targets([{"name": "r", "url": self.base + "/redirect", "expected_status": [301, 302, 307, 308],
                           "follow_redirects": False}])[0]
        with mock.patch.object(Handler, "last_request", {}):
            r = hc.check(t, "ua")
            self.assertEqual(Handler.last_request["path"], "/redirect")  # /ok was never requested
        self.assertTrue(r.ok)
        self.assertEqual(r.status, 302)


class RateLimitTests(Base):
    def test_429_counts_as_up_by_default(self):
        t = self.targets([{"name": "r", "url": self.base + "/ratelimit", "retries": 1}])[0]
        with mock.patch.object(hc.time, "sleep") as sleep:
            r = hc.check(t, "ua")
        self.assertTrue(r.ok)
        self.assertTrue(r.rate_limited)
        self.assertEqual((r.status, r.attempts), (429, 2))
        sleep.assert_called_once_with(1.0)  # honoured Retry-After (> retry_delay 0)

    def test_429_as_down_when_configured(self):
        t = self.targets([{"name": "r", "url": self.base + "/ratelimit", "treat_429_as": "down"}])[0]
        r = hc.check(t, "ua")
        self.assertFalse(r.ok)
        self.assertEqual(r.status, 429)
        self.assertIn("429", r.error)

    def test_429_then_success_retries(self):
        Handler.flaky_calls = 0
        t = self.targets([{"name": "r", "url": self.base + "/flaky429", "retries": 2}])[0]
        with mock.patch.object(hc.time, "sleep"):
            r = hc.check(t, "ua")
        self.assertTrue(r.ok)
        self.assertFalse(r.rate_limited)
        self.assertEqual((r.status, r.attempts), (200, 2))

    def test_retry_after_is_capped_and_parsed(self):
        self.assertEqual(hc._parse_retry_after("120"), 120.0)
        self.assertIsNone(hc._parse_retry_after("soon"))
        self.assertIsNone(hc._parse_retry_after(None))
        self.assertGreaterEqual(hc._parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT"), 0.0)
        t = self.targets([{"name": "r", "url": self.base + "/ratelimit", "retries": 1}])[0]
        with mock.patch.object(hc, "check_once",
                               return_value=hc.Result(t, False, 429, 1, "rate limited (HTTP 429)",
                                                      rate_limited=True, retry_after=3600)), \
                mock.patch.object(hc.time, "sleep") as sleep:
            hc.check(t, "ua")
        sleep.assert_called_once_with(hc.MAX_RETRY_AFTER)

    def test_429_in_expected_status_is_plain_success(self):
        t = self.targets([{"name": "r", "url": self.base + "/ratelimit", "expected_status": [429]}])[0]
        r = hc.check(t, "ua")
        self.assertTrue(r.ok)
        self.assertFalse(r.rate_limited)

    def test_invalid_option(self):
        with self.assertRaises(hc.ConfigError):
            hc.load_targets(json.dumps([{"name": "a", "url": "https://x.io", "treat_429_as": "maybe"}]), "")


class SummaryTests(Base):
    # 2026-11-28 00:07:00 UTC == 09:07 KST
    T9 = 1795824420

    def test_parse_hours(self):
        self.assertEqual(hc.parse_summary_hours(None), [9, 17])
        self.assertEqual(hc.parse_summary_hours(""), [9, 17])
        self.assertEqual(hc.parse_summary_hours("18, 8,8"), [8, 18])
        self.assertEqual(hc.parse_summary_hours("off"), [])
        for bad in ("25", "nine", "-1"):
            with self.assertRaises(hc.ConfigError):
                hc.parse_summary_hours(bad)

    def test_due_slot_once_per_slot_with_window(self):
        state = {"version": 1, "targets": {}}
        with mock.patch.dict(os.environ, {"ALERT_TIMEZONE": "Asia/Seoul"}):
            self.assertEqual(hc.due_summary_slot(state, self.T9, [9, 17]), "2026-11-28 09")
            hc.mark_summary_sent(state, "2026-11-28 09")
            self.assertIsNone(hc.due_summary_slot(state, self.T9 + 3600, [9, 17]))   # 10:07, already sent
            self.assertIsNone(hc.due_summary_slot(state, self.T9 - 3600, [9, 17]))   # 08:07
            fresh = {"version": 1, "targets": {}}
            self.assertEqual(hc.due_summary_slot(fresh, self.T9 + 5400, [9]), "2026-11-28 09")  # delayed to 10:37
            self.assertIsNone(hc.due_summary_slot(fresh, self.T9 + 7200, [9]))        # 11:07: window passed
            self.assertEqual(hc.due_summary_slot(fresh, self.T9 + 8 * 3600, [9, 17]), "2026-11-28 17")
            # Window crossing midnight: 23h slot seen at 00:30 next day
            self.assertEqual(hc.due_summary_slot(fresh, self.T9 + 15 * 3600 + 1380, [23]), "2026-11-28 23")

    def test_summary_once_with_10_minute_runs(self):
        with mock.patch.dict(os.environ, {"ALERT_TIMEZONE": "Asia/Seoul"}):
            state: dict = {}
            sent = []
            start = self.T9 - 7 * 60 - 1800  # 08:30 KST
            for i in range(24):  # 08:30 .. 12:20, every 10 minutes
                slot = hc.due_summary_slot(state, start + i * 600, [9, 17])
                if slot:
                    hc.mark_summary_sent(state, slot)
                    sent.append(slot)
            self.assertEqual(sent, ["2026-11-28 09"])

    def test_response_time_in_seconds(self):
        self.assertEqual([hc._secs(ms) for ms in (10, 182, 651, 1000, 1250, 9949, 9950, 20400)],
                         ["0.1s", "0.2s", "0.7s", "1s", "1.2s", "9.9s", "10s", "20s"])

    def test_summary_message(self):
        a, b = self.targets([{"name": "a", "url": "https://a.example/"}, {"name": "b", "url": "https://b.example/"}])
        with mock.patch.dict(os.environ, {"ALERT_TIMEZONE": "Asia/Seoul"}):
            ok = hc.build_summary([hc.Result(a, True, 200, 182, "", 1), hc.Result(b, True, 429, 10, "", 3,
                                                                                 rate_limited=True)], self.T9)
            bad = hc.build_summary([hc.Result(a, True, 200, 182, "", 1),
                                    hc.Result(b, False, None, 15000, "timeout after 15s", 3)], self.T9)
        self.assertEqual(ok, ["✅ 서비스 체크 정상 (2/2)\n• 확인 시각: 2026-11-28 09:07:00\n\n"
                              '✅ <code>200 0.2s</code> <a href="https://a.example/">a.example</a>\n'
                              '✅ <code>429 0.1s</code> <a href="https://b.example/">b.example</a> · rate limited'])
        # Failed targets come first, in bold, then a blank line and the healthy ones.
        self.assertEqual(bad, ["⚠️ 서비스 체크 상태: 비정상 1건 (1/2 정상)\n• 확인 시각: 2026-11-28 09:07:00\n\n"
                               '<b>💀 <code>  -    -</code> <a href="https://b.example/">b.example</a>\n'
                               "   timeout after 15s</b>\n\n"
                               '✅ <code>200 0.2s</code> <a href="https://a.example/">a.example</a>'])

    def test_summary_message_includes_fail_stage(self):
        a, b = self.targets([{"name": "a", "url": "https://a.example/"}, {"name": "b", "url": "https://b.example/"}])
        with mock.patch.dict(os.environ, {"ALERT_TIMEZONE": "Asia/Seoul"}):
            bad = hc.build_summary([
                hc.Result(a, True, 200, 182, "", 1),
                hc.Result(b, False, None, 15000, "timeout after 15s", 3, kind="read_timeout",
                          fail_stage="TTFB", cause="🐢 응답 지연 (서버는 켜져 있음)"),
            ], self.T9)
        self.assertIn("[TTFB] 🐢 응답 지연 (서버는 켜져 있음) · 응답 대기 타임아웃", bad[0])
    def _run_main(self, d, extra_env, argv=()):
        cfg = json.dumps({"defaults": {"retries": 0, "confirm_delay": 0}, "targets": [{"name": "ok", "url": self.base + "/ok"}]})
        env = {"TARGETS_JSON": cfg, "TELEGRAM_BOT_TOKEN": "123:abc", "TELEGRAM_CHAT_ID": "42", **extra_env}
        with mock.patch.dict(os.environ, env), mock.patch.object(hc, "send_telegram") as tg, \
                mock.patch.object(hc.time, "time", return_value=self.T9), mock.patch("sys.stdout"):
            self.assertEqual(hc.main(["--state", os.path.join(d, "s.json"), *argv]), 0)
        return [c.args[2] for c in tg.call_args_list]

    def test_main_scheduled_summary_sent_once(self):
        with tempfile.TemporaryDirectory() as d:
            env = {"SUMMARY_HOURS": "9,17", "ALERT_TIMEZONE": "Asia/Seoul"}
            first = self._run_main(d, env)
            self.assertEqual(len(first), 1)
            self.assertTrue(first[0].startswith("✅ 서비스 체크 정상 (1/1)"))
            self.assertEqual(self._run_main(d, env), [])  # same slot: not again

    def test_main_manual_summary_always(self):
        with tempfile.TemporaryDirectory() as d:
            msgs = self._run_main(d, {"SUMMARY_HOURS": "off"}, ["--summary"])
            self.assertEqual(len(msgs), 1)
            self.assertIn("서비스 체크 정상 (1/1)", msgs[0])
            self.assertEqual(len(self._run_main(d, {"SUMMARY_HOURS": "off"}, ["--summary"])), 1)

    def test_main_forced_summary_counts_for_slot(self):
        with tempfile.TemporaryDirectory() as d:
            env = {"SUMMARY_HOURS": "9,17", "ALERT_TIMEZONE": "Asia/Seoul"}
            self.assertEqual(len(self._run_main(d, env, ["--summary"])), 1)
            self.assertEqual(self._run_main(d, env), [])  # 9h slot already covered

    def test_main_dispatch_without_summary_is_quiet(self):
        # Hourly runs triggered externally (cron-job.org) send nothing when all is OK.
        with tempfile.TemporaryDirectory() as d:
            for _ in range(3):
                self.assertEqual(self._run_main(d, {"SUMMARY_HOURS": "13"}), [])

    def test_main_no_summary_outside_slots(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(self._run_main(d, {"SUMMARY_HOURS": "13"}), [])


class StateTests(Base):
    def _result(self, t, ok):
        return hc.Result(t, ok, 200 if ok else 503, 10, "" if ok else "unexpected status 503", 1)

    def test_transitions(self):
        t = self.targets([{"name": "s", "url": "https://x.io"}])[0]
        state = {"version": 1, "targets": {}}
        self.assertEqual(hc.apply_results(state, [self._result(t, True)], 0), [])
        ev = hc.apply_results(state, [self._result(t, False)], 100)
        self.assertEqual([e.kind for e in ev], ["down"])
        self.assertEqual(hc.apply_results(state, [self._result(t, False)], 200), [])  # no spam
        ev = hc.apply_results(state, [self._result(t, True)], 400)
        self.assertEqual([e.kind for e in ev], ["recovered"])
        self.assertEqual(ev[0].down_since, 100)

    def test_alert_after_and_reminder(self):
        t = self.targets([{"name": "s", "url": "https://x.io", "alert_after": 2, "reminder_minutes": 10}])[0]
        state = {"version": 1, "targets": {}}
        self.assertEqual(hc.apply_results(state, [self._result(t, False)], 0), [])
        self.assertEqual([e.kind for e in hc.apply_results(state, [self._result(t, False)], 300)], ["down"])
        self.assertEqual(state["targets"][t.key]["down_since"], 0)
        self.assertEqual(hc.apply_results(state, [self._result(t, False)], 600), [])
        self.assertEqual([e.kind for e in hc.apply_results(state, [self._result(t, False)], 900)], ["still_down"])

    def test_blip_below_threshold_is_silent(self):
        t = self.targets([{"name": "s", "url": "https://x.io", "alert_after": 2}])[0]
        state = {"version": 1, "targets": {}}
        hc.apply_results(state, [self._result(t, False)], 0)
        self.assertEqual(hc.apply_results(state, [self._result(t, True)], 300), [])

    def test_state_has_no_secrets(self):
        t = self.targets([{"name": "s", "url": "https://secret-host.example/path?token=zzzz"}])[0]
        state = {"version": 1, "targets": {}}
        hc.apply_results(state, [self._result(t, False)], 0)
        dumped = json.dumps(state)
        self.assertNotIn("secret-host", dumped)
        self.assertNotIn("zzzz", dumped)

    def test_removed_targets_forgotten(self):
        t = self.targets([{"name": "s", "url": "https://x.io"}])[0]
        state = {"version": 1, "targets": {"old": {"status": "down"}}}
        hc.apply_results(state, [self._result(t, True)], 0)
        self.assertNotIn("old", state["targets"])


class OutputTests(Base):
    def test_redaction(self):
        self.targets([{"name": "api", "url": "https://secret-host.example/x"}])
        self.assertNotIn("secret-host", hc.REDACT.clean("error for https://secret-host.example/x and secret-host.example"))

    # 2026-11-28 01:30:25 UTC == 2026-11-28 10:30:25 KST
    T0 = 1795829425

    def _ev(self, kind, t, status, error="", down_since=None):
        ok = kind == "recovered"
        return hc.Event(kind, hc.Result(t, ok, status, 5, error, 1 if ok else 3), down_since)

    def test_down_only_combined(self):
        a, b = self.targets([{"name": "a", "url": "https://a.example/health", "params": {"x": "1"}},
                             {"name": "b", "url": "https://b.example/"}])
        events = [self._ev("down", a, 503, "unexpected status 503", self.T0),
                  self._ev("down", b, None, "timeout after 15s", self.T0)]
        with mock.patch.dict(os.environ, {"ALERT_TIMEZONE": "Asia/Seoul"}):
            msgs = hc.build_messages(events, self.T0)
        self.assertEqual(msgs, [
            "🚨 <b>서비스 장애 감지</b> (2건)\n"
            "🕒 2026-11-28 10:30:25\n"
            "\n"
            "━━━━━━━━━━━━━━━━━━\n"
            '🔴 <b><a href="https://a.example/health?x=1">a.example/health?x=1</a></b>\n'
            "• 상태: <code>HTTP 503</code> · 시도 3회\n"
            "• 구간: DNS ✅ → TCP ✅ → TLS ✅ → TTFB ✅ → HTTP ❌ (503)\n"
            "\n"
            "━━━━━━━━━━━━━━━━━━\n"
            '🔴 <b><a href="https://b.example/">b.example</a></b>\n'
            "• 상태: <code>응답 없음</code> · 시도 3회\n"
            "• 원인: timeout after 15s"
        ])

    def test_recovered_only_and_still_down_only(self):
        a, = self.targets([{"name": "a", "url": "https://a.example/"}])
        with mock.patch.dict(os.environ, {"ALERT_TIMEZONE": "Asia/Seoul"}):
            ok = hc.build_messages([self._ev("recovered", a, 200, down_since=self.T0)], self.T0 + 7200)
            still = hc.build_messages([self._ev("still_down", a, 502, "unexpected status 502", self.T0)],
                                      self.T0 + 3600)
        self.assertEqual(ok, [
            "✅ <b>서비스 정상 복구</b> (1건)\n"
            "🕒 2026-11-28 12:30:25\n\n"
            "━━━━━━━━━━━━━━━━━━\n"
            '✅ <code>200 0.1s</code> <a href="https://a.example/">a.example</a>'
        ])
        self.assertEqual(still, [
            "⚠️ <b>서비스 장애 지속</b> (1건)\n"
            "🕒 2026-11-28 11:30:25\n\n"
            "━━━━━━━━━━━━━━━━━━\n"
            '🔴 <b><a href="https://a.example/">a.example</a></b>\n'
            "• 상태: <code>HTTP 502</code> · 시도 3회 · 지속 1시간\n"
            "• 구간: DNS ✅ → TCP ✅ → TLS ✅ → TTFB ✅ → HTTP ❌ (502)"
        ])

    def test_mixed_run(self):
        a, b = self.targets([{"name": "a", "url": "https://a.example/"}, {"name": "b", "url": "https://b.example/"}])
        now = self.T0 + 2 * 3600 + 405  # 12:37:10 KST
        events = [self._ev("recovered", b, 200, down_since=now - 7200),
                  self._ev("down", a, 502, "unexpected status 502", now)]
        with mock.patch.dict(os.environ, {"ALERT_TIMEZONE": "Asia/Seoul"}):
            msgs = hc.build_messages(events, now)
        self.assertEqual(msgs, [
            "📋 <b>서비스 체크 결과</b>\n"
            "🕒 2026-11-28 12:37:10\n"
            "\n"
            "🚨 <b>장애 감지 (1건)</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            '🔴 <b><a href="https://a.example/">a.example</a></b>\n'
            "• 상태: <code>HTTP 502</code> · 시도 3회\n"
            "• 구간: DNS ✅ → TCP ✅ → TLS ✅ → TTFB ✅ → HTTP ❌ (502)\n"
            "\n"
            "✅ <b>정상 복구 (1건)</b>\n"
            "━━━━━━━━━━━━━━━━━━\n"
            '✅ <code>200 0.1s</code> <a href="https://b.example/">b.example</a>'
        ])

    def test_long_message_is_split(self):
        targets = self.targets([{"name": f"t{i}", "url": f"https://host{i}.example/" + "p" * 80} for i in range(60)])
        events = [self._ev("down", t, 503, "unexpected status 503", self.T0) for t in targets]
        msgs = hc.build_messages(events, self.T0)
        self.assertGreater(len(msgs), 1)
        self.assertTrue(all(len(m) <= hc.TELEGRAM_MAX_LEN for m in msgs))
        self.assertTrue(msgs[1].startswith("🚨 <b>서비스 장애 감지</b> (60건) (계속)\n🕒"))
        for m in msgs:  # every part is valid HTML on its own
            self.assertEqual(m.count("<b>"), m.count("</b>"))
            self.assertEqual(m.count("<code>"), m.count("</code>"))
        self.assertIn("(계속)", msgs[1])
        joined = "\n".join(msgs)
        for i in range(60):
            self.assertIn(f"https://host{i}.example/", joined)
        self.assertIn('">host59.example/', msgs[-1])

    def test_split_mixed_repeats_section_title(self):
        a, b, c = self.targets([{"name": n, "url": f"https://{n}.example/"} for n in "abc"])
        events = [self._ev("down", a, 500, "unexpected status 500", 0), self._ev("down", b, 500, "unexpected status 500", 0),
                  self._ev("recovered", c, 200, down_since=0)]
        msgs = hc.build_messages(events, 0, limit=350)
        self.assertGreater(len(msgs), 1)
        self.assertTrue(all(len(m) <= 350 for m in msgs))
        for m in msgs:
            self.assertEqual(m.count("<b>"), m.count("</b>"))
        for m in msgs[1:]:
            self.assertIn("(계속)", m.splitlines()[0])
            self.assertRegex(m.splitlines()[3], r"^(🚨 <b>장애 감지|✅ <b>정상 복구) \(\d건\)</b>$")

    def test_extra_reason_and_escaping(self):
        t = self.targets([{"name": "<api>", "url": "https://svc.example/?a=1&b=2", "show_url": False}])[0]
        msg = hc.build_messages([self._ev("down", t, 200, "expected text not found in response body", 0)], 0)[0]
        self.assertIn("🔴 <b>&lt;api&gt;</b>", msg)
        self.assertIn("• 상태: <code>HTTP 200</code>", msg)
        self.assertIn("• 원인: expected text not found in response body", msg)
        self.assertNotIn("svc.example", msg)
        t2 = self.targets([{"name": "x", "url": "https://svc.example/?a=1&b=2"}])[0]
        msg = hc.build_messages([self._ev("down", t2, 500, "unexpected status 500", 0)], 0)[0]
        self.assertIn('<a href="https://svc.example/?a=1&amp;b=2">svc.example/?a=1&amp;b=2</a>', msg)

    def test_main_dry_run_does_not_leak(self):
        cfg = json.dumps({"defaults": {"retries": 0, "confirm_delay": 0}, "targets": [
            {"name": "ok", "url": self.base + "/ok"},
            {"name": "bad", "url": self.base + "/fail"},
        ]})
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.dict(os.environ, {"TARGETS_JSON": cfg}), \
                mock.patch("sys.stdout") as out:
            state = os.path.join(d, "state.json")
            code = hc.main(["--dry-run", "--state", state])
            printed = "".join(c.args[0] for c in out.write.call_args_list)
            self.assertEqual(code, 0)
            self.assertIn("서비스 장애 감지", printed)
            # On GitHub Actions the only lines allowed to carry the host are
            # ::add-mask:: commands, which the runner consumes instead of displaying.
            leaked = [line for line in printed.splitlines()
                      if "127.0.0.1" in line and not line.startswith("::add-mask::")]
            self.assertEqual(leaked, [])
            with open(state) as f:
                self.assertEqual(len(json.load(f)["targets"]), 2)

    def test_send_failure_keeps_state(self):
        cfg = json.dumps({"defaults": {"retries": 0, "confirm_delay": 0}, "targets": [{"name": "bad", "url": self.base + "/fail"}]})
        env = {"TARGETS_JSON": cfg, "TELEGRAM_BOT_TOKEN": "123:abc", "TELEGRAM_CHAT_ID": "42"}
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, env), \
                mock.patch.object(hc, "send_telegram", side_effect=RuntimeError("boom")), \
                mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            state = os.path.join(d, "state.json")
            self.assertEqual(hc.main(["--state", state]), 2)
            self.assertFalse(os.path.exists(state))


class ReportTests(Base):
    def _results(self):
        ok_t, bad_t = self.targets([{"name": "ok", "url": self.base + "/ok"},
                                    {"name": "bad", "url": self.base + "/fail"}])
        return [hc.Result(ok_t, True, 200, 5, "", 1), hc.Result(bad_t, False, 503, 7, "unexpected status 503", 3)]

    def test_should_report(self):
        results = self._results()
        all_ok = [results[0]]
        self.assertTrue(hc.should_report("error", results))
        self.assertFalse(hc.should_report("error", all_ok))
        self.assertTrue(hc.should_report("all", all_ok))
        self.assertTrue(hc.should_report("all", results))

    def test_payload(self):
        results = self._results()
        state = {"version": 1, "targets": {}}
        events = hc.apply_results(state, results, 1_700_000_000)
        payload = hc.build_report(results, events, state, 1_700_000_000, None)
        self.assertEqual(payload["summary"], {"total": 2, "up": 1, "down": 1})
        bad = payload["results"][1]
        self.assertEqual((bad["name"], bad["ok"], bad["status_code"], bad["event"], bad["state"]),
                         ("bad", False, 503, "down", "down"))
        self.assertEqual(bad["down_since"], "2023-11-14T22:13:20Z")
        self.assertIsNone(payload["results"][0]["error"])
        self.assertEqual(payload["runner"], {})
        self.assertIsNone(payload["results"][0]["probe"])

    def test_payload_has_runner_attempts_and_probe(self):
        results = self._results()
        bad = results[1]
        bad.status, bad.kind, bad.history, bad.confirmed = None, "connect_timeout", ["connect_timeout"] * 2, True
        bad.probe = hc.Probe(443, "ok", "timeout", 3001, "x", ips=["203.0.113.10", "2001:db8::1"])
        state = {"version": 1, "targets": {}}
        events = hc.apply_results(state, results, 1_700_000_000)
        runner = {"os": "Linux", "region": "eastus2"}
        payload = hc.build_report(results, events, state, 1_700_000_000, None, runner)
        self.assertEqual(payload["runner"], runner)
        item = payload["results"][1]
        self.assertEqual(item["attempt_kinds"], ["connect_timeout", "connect_timeout"])
        self.assertTrue(item["confirmed"])
        self.assertEqual(item["probe"], {"dns": "ok", "tcp": "timeout", "tcp_ms": 3001, "port": 443,
                                         "resolved_ips": ["203.0.113.10", "2001:db8::1"]})
        self.assertNotIn("detail", item["probe"])  # probe detail stays Telegram-only
        ok_item = payload["results"][0]
        self.assertIsNone(ok_item["attempt_kinds"])
        self.assertIsNone(ok_item["confirmed"])

    def test_probe_keeps_resolved_ips(self):
        t = self.targets([{"name": "ok", "url": self.base + "/ok"}])[0]
        probe = hc.probe_host(t)
        self.assertEqual(probe.tcp, "open")
        self.assertIn("127.0.0.1", probe.ips)

    def test_runner_info_from_env(self):
        env = {"RUNNER_OS": "Linux", "RUNNER_ARCH": "X64", "RUNNER_NAME": "GitHub Actions 7",
               "RUNNER_ENVIRONMENT": "github-hosted", "RUNNER_REGION": "westus2"}
        with mock.patch.dict(os.environ, env), mock.patch.object(hc, "azure_region") as imds:
            info = hc.runner_info()
            imds.assert_not_called()  # explicit RUNNER_REGION wins
        self.assertEqual(info, {"os": "Linux", "arch": "X64", "name": "GitHub Actions 7",
                                "environment": "github-hosted", "region": "westus2"})

    def test_runner_region_from_imds_only_in_actions(self):
        with mock.patch.dict(os.environ, {"RUNNER_ENVIRONMENT": "github-hosted"}), \
                mock.patch.object(hc, "azure_region", return_value="eastus") as imds:
            os.environ.pop("RUNNER_REGION", None)
            with mock.patch.object(hc, "IN_ACTIONS", True):
                self.assertEqual(hc.runner_info()["region"], "eastus")
            with mock.patch.object(hc, "IN_ACTIONS", False):
                self.assertIsNone(hc.runner_info()["region"])
            with mock.patch.object(hc, "IN_ACTIONS", True), \
                    mock.patch.dict(os.environ, {"RUNNER_ENVIRONMENT": "self-hosted"}):
                self.assertIsNone(hc.runner_info()["region"])
            self.assertEqual(imds.call_count, 1)

    def test_azure_region_rejects_garbage_and_errors(self):
        class Resp:
            def __init__(self, body): self.body = body
            def read(self, n): return self.body
            def __enter__(self): return self
            def __exit__(self, *a): return False

        for body, expected in ((b"eastus2\n", "eastus2"), (b"<html>", None)):
            opener = mock.Mock()
            opener.open.return_value = Resp(body)
            with mock.patch("urllib.request.build_opener", return_value=opener):
                self.assertEqual(hc.azure_region(), expected)
        opener = mock.Mock()
        opener.open.side_effect = OSError("no route")
        with mock.patch("urllib.request.build_opener", return_value=opener):
            self.assertIsNone(hc.azure_region())

    def test_main_skips_report_when_all_ok_in_error_mode(self):
        cfg = json.dumps({"defaults": {"retries": 0, "confirm_delay": 0}, "targets": [{"name": "ok", "url": self.base + "/ok"}]})
        env = {"TARGETS_JSON": cfg, "TELEGRAM_BOT_TOKEN": "123:abc", "TELEGRAM_CHAT_ID": "42",
               "REPORT_URL": self.base + "/report", "REPORT_MODE": "error"}
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, env), \
                mock.patch.object(hc, "send_report") as rpt, \
                mock.patch.object(hc, "send_telegram") as tg, mock.patch("sys.stdout"):
            self.assertEqual(hc.main(["--state", os.path.join(d, "s.json")]), 0)
            tg.assert_not_called()
            rpt.assert_not_called()

    def test_main_reports_all_by_default(self):
        cfg = json.dumps({"defaults": {"retries": 0, "confirm_delay": 0}, "targets": [{"name": "ok", "url": self.base + "/ok"}]})
        env = {"TARGETS_JSON": cfg, "TELEGRAM_BOT_TOKEN": "123:abc", "TELEGRAM_CHAT_ID": "42",
               "REPORT_URL": self.base + "/report"}
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, env), \
                mock.patch.object(hc, "send_telegram"), mock.patch("sys.stdout"):
            os.environ.pop("REPORT_MODE", None)
            self.assertEqual(hc.main(["--state", os.path.join(d, "s.json")]), 0)
        body = json.loads(Handler.last_request["body"])
        self.assertEqual(body["summary"], {"total": 1, "up": 1, "down": 0})
        self.assertEqual([r["name"] for r in body["results"]], ["ok"])

    def test_main_reports_all_when_mode_is_all(self):
        cfg = json.dumps({"defaults": {"retries": 0, "confirm_delay": 0}, "targets": [{"name": "ok", "url": self.base + "/ok"}]})
        env = {"TARGETS_JSON": cfg, "TELEGRAM_BOT_TOKEN": "123:abc", "TELEGRAM_CHAT_ID": "42",
               "REPORT_URL": self.base + "/report", "REPORT_MODE": "all"}
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, env), \
                mock.patch.object(hc, "send_telegram") as tg, mock.patch("sys.stdout"):
            self.assertEqual(hc.main(["--state", os.path.join(d, "s.json")]), 0)
            tg.assert_not_called()
        self.assertEqual(Handler.last_request["path"], "/report")
        body = json.loads(Handler.last_request["body"])
        self.assertEqual(body["summary"], {"total": 1, "up": 1, "down": 0})
        self.assertEqual([r["name"] for r in body["results"]], ["ok"])

    def test_main_sends_only_errors_in_error_mode(self):
        cfg = json.dumps({"defaults": {"retries": 0, "confirm_delay": 0}, "targets": [
            {"name": "ok", "url": self.base + "/ok"},
            {"name": "bad", "url": self.base + "/fail"},
        ]})
        env = {"TARGETS_JSON": cfg, "TELEGRAM_BOT_TOKEN": "123:abc", "TELEGRAM_CHAT_ID": "42",
               "REPORT_URL": self.base + "/report", "REPORT_MODE": "error",
               "REPORT_HEADERS": '{"Authorization": "Bearer rpt-token"}'}
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, env), \
                mock.patch.object(hc, "send_telegram"), mock.patch("sys.stdout"):
            self.assertEqual(hc.main(["--state", os.path.join(d, "s.json")]), 0)
        req = Handler.last_request
        self.assertEqual((req["method"], req["path"]), ("POST", "/report"))
        self.assertEqual(req["headers"]["Authorization"], "Bearer rpt-token")
        body = json.loads(req["body"])
        self.assertEqual(body["summary"], {"total": 2, "up": 1, "down": 1})
        self.assertEqual([r["name"] for r in body["results"]], ["bad"])

    def test_report_failure_does_not_block_alerts(self):
        cfg = json.dumps({"defaults": {"retries": 0, "confirm_delay": 0}, "targets": [{"name": "bad", "url": self.base + "/fail"}]})
        env = {"TARGETS_JSON": cfg, "TELEGRAM_BOT_TOKEN": "123:abc", "TELEGRAM_CHAT_ID": "42",
               "REPORT_URL": self.base + "/report"}
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, env), \
                mock.patch.object(hc, "send_report", side_effect=RuntimeError("down")), \
                mock.patch.object(hc, "send_telegram") as tg, mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            self.assertEqual(hc.main(["--state", os.path.join(d, "s.json")]), 0)
            tg.assert_called_once()


    def test_send_report_retries_with_backoff(self):
        Handler.fail_counts["/report-flaky"] = 3
        try:
            with mock.patch.object(hc.time, "sleep") as sl:
                hc.send_report(self.base + "/report-flaky", {}, {"x": 1})
            self.assertEqual([c.args[0] for c in sl.call_args_list], [10, 30, 60])
        finally:
            Handler.fail_counts.pop("/report-flaky", None)

    def test_send_report_gives_up_after_all_attempts(self):
        Handler.fail_counts["/report-down"] = 99
        try:
            with mock.patch.object(hc.time, "sleep") as sl, self.assertRaises(RuntimeError) as cm:
                hc.send_report(self.base + "/report-down", {}, {"x": 1})
            self.assertEqual([c.args[0] for c in sl.call_args_list], list(hc.REPORT_RETRY_DELAYS))
            self.assertEqual(Handler.fail_counts["/report-down"], 99 - (len(hc.REPORT_RETRY_DELAYS) + 1))
            self.assertIn("HTTP 503", str(cm.exception))
        finally:
            Handler.fail_counts.pop("/report-down", None)

    def test_send_report_does_not_retry_client_errors(self):
        with mock.patch.object(hc.time, "sleep") as sl, self.assertRaises(RuntimeError):
            hc.send_report(self.base + "/unauthorized", {}, {"x": 1})
        sl.assert_not_called()

    def test_report_is_sent_after_alerts(self):
        cfg = json.dumps({"defaults": {"retries": 0, "confirm_delay": 0}, "targets": [{"name": "bad", "url": self.base + "/fail"}]})
        env = {"TARGETS_JSON": cfg, "TELEGRAM_BOT_TOKEN": "123:abc", "TELEGRAM_CHAT_ID": "42",
               "REPORT_URL": self.base + "/report"}
        order: list[str] = []
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, env), \
                mock.patch.object(hc, "send_report", side_effect=lambda *a, **k: order.append("report")), \
                mock.patch.object(hc, "send_telegram", side_effect=lambda *a, **k: order.append("telegram")), \
                mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            self.assertEqual(hc.main(["--state", os.path.join(d, "s.json")]), 0)
        self.assertEqual(order[-1], "report")
        self.assertIn("telegram", order)

    def _report_delays(self, path):
        cfg = json.dumps({"defaults": {"retries": 0, "confirm_delay": 0}, "targets": [{"name": "t", "url": self.base + path}]})
        env = {"TARGETS_JSON": cfg, "TELEGRAM_BOT_TOKEN": "123:abc", "TELEGRAM_CHAT_ID": "42",
               "REPORT_URL": self.base + "/report", "REPORT_MODE": "all"}
        seen: dict = {}
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, env):
            sp = os.path.join(d, "s.json")

            def fake_report(url, headers, payload, **kw):
                seen["delays"] = kw.get("delays")
                seen["state_saved"] = os.path.exists(sp)

            with mock.patch.object(hc, "send_report", side_effect=fake_report), \
                    mock.patch.object(hc, "send_telegram"), mock.patch("sys.stdout"), mock.patch("sys.stderr"):
                self.assertEqual(hc.main(["--state", sp]), 0)
        return seen

    def test_report_uses_long_retries_when_all_up_after_state_saved(self):
        seen = self._report_delays("/ok")
        self.assertEqual(seen["delays"], hc.REPORT_RETRY_DELAYS)
        self.assertTrue(seen["state_saved"])

    def test_report_uses_quick_retries_when_target_down(self):
        seen = self._report_delays("/fail")
        self.assertEqual(seen["delays"], hc.REPORT_RETRY_DELAYS_QUICK)


class DiagnosisTests(Base):
    """Retry before alerting, and the cause shown in the alert."""

    def _closed_port(self):
        import socket
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()  # nothing listens here any more: connections are refused
        return port

    def test_refused_means_service_down(self):
        t = self.targets([{"name": "c", "url": f"http://127.0.0.1:{self._closed_port()}/", "timeout": 2}])[0]
        r = hc.check(t, "ua")
        self.assertEqual(r.kind, "refused")
        hc.explain_failures([r])
        self.assertEqual(r.probe.tcp, "refused")
        self.assertIn("서비스 꺼짐", r.cause)
        self.assertTrue(any("연결 거부" in e for e in r.evidence))

    def test_read_timeout_with_open_port_means_slow(self):
        import socket
        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(8)  # accepts TCP connections, never answers HTTP
        self.addCleanup(listener.close)
        port = listener.getsockname()[1]
        t = self.targets([{"name": "s", "url": f"http://127.0.0.1:{port}/", "timeout": 0.5}])[0]
        r = hc.check(t, "ua")
        self.assertEqual(r.kind, "read_timeout")
        self.assertIn("timeout after 0.5s", r.error)
        hc.explain_failures([r])
        self.assertEqual(r.probe.tcp, "open")
        self.assertIn("응답 지연", r.cause)
        self.assertIn("서버는 켜져 있음", r.cause)

    def test_classify_exceptions(self):
        import socket
        self.assertEqual(hc.classify_exception(socket.gaierror(-2, "Name or service not known"), True), "dns")
        self.assertEqual(hc.classify_exception(TimeoutError("timed out"), True), "connect_timeout")
        self.assertEqual(hc.classify_exception(TimeoutError("timed out"), False), "read_timeout")
        self.assertEqual(hc.classify_exception(OSError(hc.errno.EHOSTUNREACH, "No route to host"), True),
                         "unreachable")
        self.assertEqual(hc.classify_exception(ConnectionResetError(), False), "reset")

    def test_no_tcp_answer_means_host_down(self):
        t = self.targets([{"name": "h", "url": "https://h.example/", "timeout": 15}])[0]
        r = hc.Result(t, False, None, 15000, "connect timeout after 15s", 3, kind="connect_timeout",
                      history=["connect_timeout"] * 3)
        cause, evidence = hc.diagnose(r, hc.Probe(443, "ok", "timeout", 5000))
        self.assertIn("서버 꺼짐", cause)
        self.assertIn("HTTP 요청: 연결 단계 15초 타임아웃", evidence)
        self.assertIn("TCP 443 포트 직접 연결: 5초간 응답 없음", evidence)
        self.assertIn("시도 3회: 연결 타임아웃 ×3", evidence)

    def test_connect_timeout_with_open_port_means_delay(self):
        t = self.targets([{"name": "h", "url": "https://h.example/"}])[0]
        r = hc.Result(t, False, None, 15000, "connect timeout after 15s", 1, kind="connect_timeout")
        cause, _ = hc.diagnose(r, hc.Probe(443, "ok", "open", 40))
        self.assertIn("연결 지연", cause)

    def test_dns_failure(self):
        t = self.targets([{"name": "h", "url": "https://h.example/"}])[0]
        r = hc.Result(t, False, None, 3, "connection error: ...", 1, kind="dns")
        self.assertIn("DNS", hc.diagnose(r)[0])

    def test_gateway_status(self):
        t = self.targets([{"name": "g", "url": self.base + "/gateway"}])[0]
        r = hc.check(t, "ua")
        hc.explain_failures([r])
        self.assertIsNone(r.probe)  # the server answered: no need to probe
        self.assertIn("애플리케이션 다운", r.cause)
        self.assertTrue(any("502" in e for e in r.evidence))

    def test_reboot_pattern_hint(self):
        t = self.targets([{"name": "h", "url": "https://h.example/", "confirm_delay": 30}])[0]
        r = hc.Result(t, False, None, 2, "connection error: refused", 4, kind="refused",
                      history=["connect_timeout", "connect_timeout", "connect_timeout", "refused"], confirmed=True)
        cause, evidence = hc.diagnose(r, hc.Probe(443, "ok", "refused", 1))
        self.assertIn("서비스 꺼짐", cause)
        self.assertTrue(any("재부팅" in e for e in evidence))
        self.assertTrue(any("재확인에서도 실패" in e for e in evidence))

    def test_needs_confirmation(self):
        t, = self.targets([{"name": "a", "url": "https://a.example/", "confirm_delay": 30, "alert_after": 2}])
        bad = hc.Result(t, False, 503, 5, "unexpected status 503", 1)
        state = {"version": 1, "targets": {}}
        self.assertFalse(hc.needs_confirmation(bad, state))  # first of 2 failures: no alert yet
        state["targets"][t.key] = {"status": "up", "fail_count": 1}
        self.assertTrue(hc.needs_confirmation(bad, state))
        state["targets"][t.key] = {"status": "down", "fail_count": 5}
        self.assertFalse(hc.needs_confirmation(bad, state))  # already announced
        t.confirm_delay = 0
        state["targets"][t.key] = {"status": "up", "fail_count": 1}
        self.assertFalse(hc.needs_confirmation(bad, state))

    def _run_main(self, cfg):
        with tempfile.TemporaryDirectory() as d, \
                mock.patch.dict(os.environ, {"TARGETS_JSON": json.dumps(cfg)}), \
                mock.patch.object(hc.time, "sleep") as sleep, \
                mock.patch("sys.stdout") as out:
            code = hc.main(["--dry-run", "--state", os.path.join(d, "s.json")])
            printed = "".join(c.args[0] for c in out.write.call_args_list)
        return code, printed, sleep

    def test_recheck_passes_no_alert(self):
        Handler.flaky503_calls = 0
        code, printed, sleep = self._run_main({"defaults": {"retries": 0, "confirm_delay": 30},
                                               "targets": [{"name": "f", "url": self.base + "/flaky503"}]})
        self.assertEqual(code, 0)
        self.assertEqual(Handler.flaky503_calls, 2)
        sleep.assert_any_call(30.0)
        self.assertNotIn("서비스 장애 감지", printed)
        self.assertIn("passed on re-check", printed)

    def test_recheck_fails_alert_has_cause(self):
        code, printed, _ = self._run_main({"defaults": {"retries": 0, "confirm_delay": 30},
                                           "targets": [{"name": "g", "url": self.base + "/gateway"}]})
        self.assertEqual(code, 0)
        self.assertIn("서비스 장애 감지", printed)
        # The alert shows cause and stage flow, not raw evidence list.
        self.assertIn("• 상태: <code>HTTP 502</code> · 시도 2회 (재확인 포함)", printed)
        self.assertIn("• 원인: ⚙️ 애플리케이션 다운 추정", printed)
        self.assertIn("• 구간: DNS ", printed)
        self.assertIn("HTTP ❌ (502)", printed)
        self.assertNotIn("재확인에서도 실패", printed)

    def test_diagnosed_alert_is_one_line(self):
        t, = self.targets([{"name": "a", "url": "https://a.example/"}])
        r = hc.Result(t, False, None, 15000, "connect timeout after 15s", 3, kind="connect_timeout",
                      cause="🔌 서버 꺼짐 또는 네트워크 단절 추정", evidence=["TCP 443 포트 직접 연결: 5초간 응답 없음"])
        with mock.patch.dict(os.environ, {"ALERT_TIMEZONE": "Asia/Seoul"}):
            down = hc.build_messages([hc.Event("down", r, 0)], 0)[0]
            still = hc.build_messages([hc.Event("still_down", r, 0)], 3600)[0]
        self.assertEqual(down, "🚨 <b>서비스 장애 감지</b> (1건)\n🕒 1970-01-01 09:00:00\n\n"
                               "━━━━━━━━━━━━━━━━━━\n"
                               '🔴 <b><a href="https://a.example/">a.example</a></b>\n'
                               "• 상태: <code>응답 없음</code> · 시도 3회\n"
                               "• 구간: DNS ✅ → TCP ❌ (15s 타임아웃)\n"
                               "• 원인: 🔌 서버 꺼짐 또는 네트워크 단절 추정 · 연결 타임아웃")
        self.assertIn("• 상태: <code>응답 없음</code> · 시도 3회 · 지속 1시간", still)
        self.assertIn("• 원인: 🔌 서버 꺼짐 또는 네트워크 단절 추정 · 연결 타임아웃", still)
        r.status, r.kind, r.cause = 200, "content", "⚙️ 서버는 응답, 내용 이상"
        msg = hc.build_messages([hc.Event("down", r, 0)], 0)[0]
        self.assertIn("<code>HTTP 200</code>", msg)
        self.assertIn("• 구간: DNS ✅ → TCP ✅ → TLS ✅ → TTFB ✅ → 본문 ❌", msg)
        self.assertIn("• 원인: ⚙️ 서버는 응답, 내용 이상 · 응답 내용 불일치", msg)
    def test_message_without_diagnosis_is_unchanged(self):
        t, = self.targets([{"name": "a", "url": "https://a.example/"}])
        r = hc.Result(t, False, None, 5, "timeout after 15s", 3)
        msg = hc.build_messages([hc.Event("down", r, 0)], 0)[0]
        self.assertIn("• 원인: timeout after 15s", msg)
        for icon in ("🔌", "🐢", "⚙️"):
            self.assertNotIn(icon, msg)

    def test_config_validation(self):
        with self.assertRaises(hc.ConfigError):
            hc.load_targets(json.dumps([{"name": "a", "url": "https://x.io", "confirm_delay": "soon"}]), "")
        ts = hc.load_targets(json.dumps([{"name": "a", "url": "https://x.io"}]), "")
        self.assertEqual(ts[0].confirm_delay, 30.0)


class QuietHoursTests(unittest.TestCase):
    @staticmethod
    def kst(y, mo, d, h, mi=0):
        from datetime import datetime, timedelta, timezone
        return datetime(y, mo, d, h, mi, tzinfo=timezone(timedelta(hours=9))).timestamp()

    def quiet(self, ts, env=None):
        with mock.patch.dict(os.environ, {"ALERT_TIMEZONE": "Asia/Seoul", **(env or {})}), \
                mock.patch("sys.stderr"), mock.patch("sys.stdout"):
            return hc.quiet_now(ts)

    def test_parse(self):
        self.assertEqual(hc.parse_quiet_hours(None, "22-8", "Q"), (22, 8))
        self.assertEqual(hc.parse_quiet_hours(" 23 - 7 ", "22-8", "Q"), (23, 7))
        self.assertIsNone(hc.parse_quiet_hours("off", "22-8", "Q"))
        for bad in ("22", "25-8", "a-b", "22-8-1"):
            with self.assertRaises(hc.ConfigError):
                hc.parse_quiet_hours(bad, "22-8", "Q")

    def test_default_schedule(self):
        # 2026-11-30 is a Monday; 2026-12-04 Friday; 12-05 Saturday; 12-06 Sunday.
        cases = [
            ((2026, 11, 30, 7, 59), True),    # Mon early morning
            ((2026, 11, 30, 8, 0), False),    # Mon 08:00 -> sound
            ((2026, 11, 30, 21, 59), False),
            ((2026, 11, 30, 22, 0), True),    # weekday night
            ((2026, 12, 4, 23, 0), True),     # Fri night
            ((2026, 12, 5, 8, 30), True),     # Sat morning, quiet until 10
            ((2026, 12, 5, 9, 59), True),
            ((2026, 12, 5, 10, 0), False),
            ((2026, 12, 5, 22, 30), True),    # Sat night
            ((2026, 12, 6, 9, 0), True),      # Sun morning
            ((2026, 12, 6, 15, 0), False),
            ((2026, 12, 6, 23, 0), True),     # Sun night -> Mon
            ((2026, 12, 7, 8, 30), False),    # Mon 08:30 -> sound
        ]
        for args, expected in cases:
            with self.subTest(args=args):
                self.assertEqual(self.quiet(self.kst(*args)), expected)

    def test_configurable_and_off(self):
        mon_2230 = self.kst(2026, 11, 30, 22, 30)
        self.assertFalse(self.quiet(mon_2230, {"QUIET_HOURS": "off"}))
        self.assertFalse(self.quiet(mon_2230, {"QUIET_HOURS": "23-7"}))
        self.assertTrue(self.quiet(self.kst(2026, 11, 30, 13), {"QUIET_HOURS": "12-14"}))
        self.assertFalse(self.quiet(self.kst(2026, 12, 5, 9), {"QUIET_HOURS_WEEKEND": "off"}))
        # an invalid value warns and disables instead of failing the run
        self.assertFalse(self.quiet(mon_2230, {"QUIET_HOURS": "bad"}))

    def test_send_payload(self):
        sent = []

        class Resp:
            def __init__(self, req):
                sent.append(json.loads(req.data.decode()))

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b'{"ok": true}'

        with mock.patch.object(hc.urllib.request, "urlopen", lambda req, timeout: Resp(req)):
            hc.send_telegram("t", "1", "hi")
            hc.send_telegram("t", "1", "hi", silent=True)
        self.assertNotIn("disable_notification", sent[0])
        self.assertIs(sent[1]["disable_notification"], True)

    def test_main_passes_silent(self):
        with tempfile.TemporaryDirectory() as d:
            env = {"TELEGRAM_BOT_TOKEN": "123:abc", "TELEGRAM_CHAT_ID": "42", "ALERT_TIMEZONE": "Asia/Seoul"}
            for ts, expected in ((self.kst(2026, 11, 30, 23), True), (self.kst(2026, 11, 30, 12), False)):
                with mock.patch.dict(os.environ, env), mock.patch.object(hc, "send_telegram") as tg, \
                        mock.patch.object(hc.time, "time", return_value=ts), mock.patch("sys.stdout"):
                    self.assertEqual(hc.main(["--test-message", "--state", os.path.join(d, "s.json")]), 0)
                self.assertEqual(tg.call_args.kwargs["silent"], expected)

class RecoveryWatchTests(Base):
    def setUp(self):
        super().setUp()
        Handler.fail_counts = {}

    def test_parse_config(self):
        self.assertEqual(hc.parse_watch_seconds(None), 0.0)
        self.assertEqual(hc.parse_watch_seconds(""), 0.0)
        self.assertEqual(hc.parse_watch_seconds("0"), 0.0)
        self.assertEqual(hc.parse_watch_seconds("off"), 0.0)
        self.assertEqual(hc.parse_watch_seconds("450"), 450.0)
        for bad in ("abc", "-1"):
            with self.assertRaises(hc.ConfigError):
                hc.parse_watch_seconds(bad)

        self.assertEqual(hc.parse_watch_interval(None), 60.0)
        self.assertEqual(hc.parse_watch_interval("30"), 30.0)
        for bad in ("abc", "0", "4"):
            with self.assertRaises(hc.ConfigError):
                hc.parse_watch_interval(bad)

        with mock.patch.dict(os.environ, {"RECOVERY_WATCH_SECONDS": "bad"}), \
                mock.patch("sys.stderr"), mock.patch("sys.stdout"):
            self.assertEqual(hc._recovery_watch_config(), (0.0, 60.0))
        with mock.patch.dict(os.environ, {"RECOVERY_WATCH_SECONDS": "180", "RECOVERY_WATCH_INTERVAL": "1"}), \
                mock.patch("sys.stderr"), mock.patch("sys.stdout"):
            self.assertEqual(hc._recovery_watch_config(), (180.0, 60.0))

    def test_all_up_does_not_watch(self):
        cfg = json.dumps({"defaults": {"retries": 0, "confirm_delay": 0},
                          "targets": [{"name": "ok", "url": self.base + "/ok"}]})
        env = {"TARGETS_JSON": cfg, "TELEGRAM_BOT_TOKEN": "123:abc", "TELEGRAM_CHAT_ID": "42",
               "RECOVERY_WATCH_SECONDS": "450", "RECOVERY_WATCH_INTERVAL": "60"}
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, env), \
                mock.patch.object(hc.time, "sleep") as sleep, \
                mock.patch.object(hc, "send_telegram") as tg, mock.patch("sys.stdout"):
            self.assertEqual(hc.main(["--state", os.path.join(d, "s.json")]), 0)
        sleep.assert_not_called()
        tg.assert_not_called()

    def test_recovers_during_watch_sends_alert_and_report(self):
        # 1st (initial) -> 503, 2nd (watch round 1) -> 503, 3rd (watch round 2) -> 200
        Handler.fail_counts = {"/rec1": 2}
        cfg = json.dumps({"defaults": {"retries": 0, "confirm_delay": 0}, "targets": [
            {"name": "ok", "url": self.base + "/ok"},
            {"name": "flaky", "url": self.base + "/rec1"},
        ]})
        env = {"TARGETS_JSON": cfg, "TELEGRAM_BOT_TOKEN": "123:abc", "TELEGRAM_CHAT_ID": "42",
               "RECOVERY_WATCH_SECONDS": "450", "RECOVERY_WATCH_INTERVAL": "60",
               "REPORT_URL": self.base + "/report", "REPORT_MODE": "all"}
        reports = []
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, env), \
                mock.patch.object(hc.time, "sleep") as sleep, \
                mock.patch.object(hc, "send_telegram") as tg, \
                mock.patch.object(hc, "send_report", side_effect=lambda u, h, p, **kw: reports.append(p)), \
                mock.patch("sys.stdout"):
            state_path = os.path.join(d, "s.json")
            self.assertEqual(hc.main(["--state", state_path]), 0)
            with open(state_path) as f:
                saved = json.load(f)

        self.assertEqual(sleep.call_count, 2)
        msgs = [c.args[2] for c in tg.call_args_list]
        self.assertEqual(len(msgs), 2)
        self.assertIn("서비스 장애 감지", msgs[0])
        self.assertIn("서비스 정상 복구", msgs[1])

        # Initial report has both targets; recovery report has only the recovered target.
        self.assertEqual(len(reports), 2)
        self.assertEqual([r["name"] for r in reports[0]["results"]], ["ok", "flaky"])
        self.assertEqual(reports[0]["results"][1]["event"], "down")
        self.assertEqual([r["name"] for r in reports[1]["results"]], ["flaky"])
        self.assertTrue(reports[1]["results"][0]["ok"])
        self.assertEqual(reports[1]["results"][0]["event"], "recovered")
        self.assertEqual(reports[1]["results"][0]["state"], "up")

        for s in saved["targets"].values():
            self.assertEqual(s["status"], "up")
            self.assertEqual(s["fail_count"], 0)

    def test_already_down_target_recovers_during_watch(self):
        Handler.fail_counts = {"/rec2": 1}  # initial fails, watch round 1 recovers
        cfg = json.dumps({"defaults": {"retries": 0, "confirm_delay": 0},
                          "targets": [{"name": "svc", "url": self.base + "/rec2"}]})
        t = hc.load_targets(cfg, "123:abc")[0]
        env = {"TARGETS_JSON": cfg, "TELEGRAM_BOT_TOKEN": "123:abc", "TELEGRAM_CHAT_ID": "42",
               "RECOVERY_WATCH_SECONDS": "300", "RECOVERY_WATCH_INTERVAL": "60"}
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, env), \
                mock.patch.object(hc.time, "sleep") as sleep, \
                mock.patch.object(hc, "send_telegram") as tg, mock.patch("sys.stdout"):
            state_path = os.path.join(d, "s.json")
            hc.save_state(state_path, {"version": 1, "targets": {
                t.key: {"status": "down", "fail_count": 2, "down_since": 1_700_000_000, "last_alert": 1_700_000_000}
            }})
            self.assertEqual(hc.main(["--state", state_path]), 0)
            with open(state_path) as f:
                saved = json.load(f)

        self.assertEqual(sleep.call_count, 1)
        msgs = [c.args[2] for c in tg.call_args_list]
        self.assertEqual(len(msgs), 1)
        self.assertIn("서비스 정상 복구", msgs[0])
        self.assertEqual(saved["targets"][t.key]["status"], "up")

    def test_stays_down_stops_at_budget_without_inflating_fail_count(self):
        cfg = json.dumps({"defaults": {"retries": 0, "confirm_delay": 0},
                          "targets": [{"name": "bad", "url": self.base + "/fail"}]})
        t = hc.load_targets(cfg, "123:abc")[0]
        env = {"TARGETS_JSON": cfg, "TELEGRAM_BOT_TOKEN": "123:abc", "TELEGRAM_CHAT_ID": "42",
               "RECOVERY_WATCH_SECONDS": "180", "RECOVERY_WATCH_INTERVAL": "60",
               "REPORT_URL": self.base + "/report", "REPORT_MODE": "all"}
        reports = []
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, env), \
                mock.patch.object(hc.time, "sleep") as sleep, \
                mock.patch.object(hc, "send_telegram") as tg, \
                mock.patch.object(hc, "send_report", side_effect=lambda u, h, p, **kw: reports.append(p)), \
                mock.patch("sys.stdout"):
            state_path = os.path.join(d, "s.json")
            self.assertEqual(hc.main(["--state", state_path, "--fail-on-down"]), 3)
            with open(state_path) as f:
                saved = json.load(f)

        self.assertEqual(sleep.call_count, 3)
        self.assertEqual(tg.call_count, 1)       # only initial down alert
        self.assertEqual(len(reports), 1)        # only initial report, no spam during watch
        self.assertEqual(saved["targets"][t.key]["status"], "down")
        self.assertEqual(saved["targets"][t.key]["fail_count"], 1)

    def test_alert_after_pending_target_is_not_watched(self):
        cfg = json.dumps({"defaults": {"retries": 0, "confirm_delay": 0},
                          "targets": [{"name": "bad", "url": self.base + "/fail", "alert_after": 2}]})
        env = {"TARGETS_JSON": cfg, "TELEGRAM_BOT_TOKEN": "123:abc", "TELEGRAM_CHAT_ID": "42",
               "RECOVERY_WATCH_SECONDS": "450", "RECOVERY_WATCH_INTERVAL": "60"}
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, env), \
                mock.patch.object(hc.time, "sleep") as sleep, \
                mock.patch.object(hc, "send_telegram") as tg, mock.patch("sys.stdout"):
            self.assertEqual(hc.main(["--state", os.path.join(d, "s.json")]), 0)
        sleep.assert_not_called()
        tg.assert_not_called()

    def test_partial_recovery_watches_remaining_target(self):
        # a recovers on round 1; b recovers on round 2
        Handler.fail_counts = {"/ra": 1, "/rb": 2}
        cfg = json.dumps({"defaults": {"retries": 0, "confirm_delay": 0}, "targets": [
            {"name": "a", "url": self.base + "/ra"},
            {"name": "b", "url": self.base + "/rb"},
        ]})
        env = {"TARGETS_JSON": cfg, "TELEGRAM_BOT_TOKEN": "123:abc", "TELEGRAM_CHAT_ID": "42",
               "RECOVERY_WATCH_SECONDS": "300", "RECOVERY_WATCH_INTERVAL": "60"}
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, env), \
                mock.patch.object(hc.time, "sleep") as sleep, \
                mock.patch.object(hc, "send_telegram") as tg, mock.patch("sys.stdout"):
            self.assertEqual(hc.main(["--state", os.path.join(d, "s.json")]), 0)
        self.assertEqual(sleep.call_count, 2)
        msgs = [c.args[2] for c in tg.call_args_list]
        self.assertEqual(len(msgs), 3)
        self.assertIn("서비스 장애 감지</b> (2건)", msgs[0])
        self.assertIn("/ra", msgs[1])
        self.assertNotIn("/rb", msgs[1])
        self.assertIn("/rb", msgs[2])

    def test_recovery_telegram_failure_retries_next_round(self):
        Handler.fail_counts = {"/rec3": 1}
        cfg = json.dumps({"defaults": {"retries": 0, "confirm_delay": 0},
                          "targets": [{"name": "svc", "url": self.base + "/rec3"}]})
        t = hc.load_targets(cfg, "123:abc")[0]
        env = {"TARGETS_JSON": cfg, "TELEGRAM_BOT_TOKEN": "123:abc", "TELEGRAM_CHAT_ID": "42",
               "RECOVERY_WATCH_SECONDS": "300", "RECOVERY_WATCH_INTERVAL": "60"}
        # 1st call (down): ok, 2nd call (recovery round 1): fails, 3rd call (recovery round 2): ok
        calls = [None, RuntimeError("tg timeout"), None]

        def fake_tg(*args, **kwargs):
            res = calls.pop(0)
            if isinstance(res, Exception):
                raise res

        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, env), \
                mock.patch.object(hc.time, "sleep") as sleep, \
                mock.patch.object(hc, "send_telegram", side_effect=fake_tg) as tg, \
                mock.patch("sys.stdout"), mock.patch("sys.stderr"):
            state_path = os.path.join(d, "s.json")
            self.assertEqual(hc.main(["--state", state_path]), 0)
            with open(state_path) as f:
                saved = json.load(f)

        self.assertEqual(sleep.call_count, 2)
        self.assertEqual(tg.call_count, 3)
        self.assertEqual(saved["targets"][t.key]["status"], "up")

    def test_error_report_mode_skips_recovery_report(self):
        Handler.fail_counts = {"/rec4": 1}
        cfg = json.dumps({"defaults": {"retries": 0, "confirm_delay": 0},
                          "targets": [{"name": "svc", "url": self.base + "/rec4"}]})
        env = {"TARGETS_JSON": cfg, "TELEGRAM_BOT_TOKEN": "123:abc", "TELEGRAM_CHAT_ID": "42",
               "RECOVERY_WATCH_SECONDS": "300", "RECOVERY_WATCH_INTERVAL": "60",
               "REPORT_URL": self.base + "/report", "REPORT_MODE": "error"}
        reports = []
        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, env), \
                mock.patch.object(hc.time, "sleep"), \
                mock.patch.object(hc, "send_telegram") as tg, \
                mock.patch.object(hc, "send_report", side_effect=lambda u, h, p, **kw: reports.append(p)), \
                mock.patch("sys.stdout"):
            self.assertEqual(hc.main(["--state", os.path.join(d, "s.json")]), 0)
        self.assertEqual(tg.call_count, 2)   # down + recovered
        self.assertEqual(len(reports), 1)    # only the initial error report


class StageTimingTests(Base):
    """Per-stage timing capture (DNS -> TCP -> TLS -> TTFB -> TRANSFER/HTTP/BODY/SLOW)."""

    def test_ok_and_body_mismatch_timings(self):
        t = self.targets([{"name": "ok", "url": self.base + "/ok", "expected_body_contains": "ok"}])[0]
        r = hc.check(t, "ua")
        self.assertTrue(r.ok)
        self.assertEqual(r.fail_stage, "")
        self.assertIsNotNone(r.timings)
        self.assertIsNotNone(r.timings.dns_ms)
        self.assertIsNotNone(r.timings.tcp_ms)
        self.assertIsNone(r.timings.tls_ms)
        self.assertIsNotNone(r.timings.ttfb_ms)
        self.assertIsNotNone(r.timings.transfer_ms)
        self.assertEqual(r.timings.resolved_ips, ["127.0.0.1"])

        bad_body = self.targets([{"name": "bm", "url": self.base + "/ok", "expected_body_contains": "missing"}])[0]
        rb = hc.check(bad_body, "ua")
        self.assertFalse(rb.ok)
        self.assertEqual((rb.kind, rb.fail_stage), ("content", "BODY"))
        self.assertIsNotNone(rb.timings.transfer_ms)

    def test_http_and_slow_stages(self):
        t_http = self.targets([{"name": "h", "url": self.base + "/fail"}])[0]
        rh = hc.check(t_http, "ua")
        self.assertEqual((rh.status, rh.kind, rh.fail_stage), (503, "http", "HTTP"))

        t_slow = self.targets([{"name": "s", "url": self.base + "/ok", "max_response_ms": 1}])[0]
        with mock.patch.object(hc, "_ms", side_effect=[0, 0, 0, 10]):
            rs = hc.check(t_slow, "ua")
        self.assertFalse(rs.ok)
        self.assertEqual((rs.kind, rs.fail_stage), ("slow", "SLOW"))

    def test_tcp_refused_and_ttfb_timeout_stages(self):
        import socket
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        closed_port = s.getsockname()[1]
        s.close()

        t_ref = self.targets([{"name": "ref", "url": f"http://127.0.0.1:{closed_port}/", "timeout": 2}])[0]
        rr = hc.check(t_ref, "ua")
        self.assertEqual((rr.kind, rr.fail_stage), ("refused", "TCP"))
        self.assertIsNotNone(rr.timings.dns_ms)
        self.assertIsNone(rr.timings.tcp_ms)

        listener = socket.socket()
        listener.bind(("127.0.0.1", 0))
        listener.listen(8)
        self.addCleanup(listener.close)
        open_port = listener.getsockname()[1]

        t_ttfb = self.targets([{"name": "ttfb", "url": f"http://127.0.0.1:{open_port}/", "timeout": 0.4}])[0]
        rt = hc.check(t_ttfb, "ua")
        self.assertEqual((rt.kind, rt.fail_stage), ("read_timeout", "TTFB"))
        self.assertIsNotNone(rt.timings.tcp_ms)
        self.assertIsNone(rt.timings.ttfb_ms)

    def test_dns_and_tls_stages_mocked(self):
        import socket
        import ssl

        t_dns = self.targets([{"name": "d", "url": "https://nonexistent.invalid/"}])[0]
        with mock.patch("socket.getaddrinfo", side_effect=socket.gaierror(-2, "not known")):
            rd = hc.check(t_dns, "ua")
        self.assertEqual((rd.kind, rd.fail_stage), ("dns", "DNS"))

        t_tls = self.targets([{"name": "tls", "url": "https://tls-fail.example/"}])[0]
        fake_sock = mock.Mock()
        with mock.patch("socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.10", 443))]), \
                mock.patch("socket.socket", return_value=fake_sock), \
                mock.patch.object(ssl.SSLContext, "wrap_socket", side_effect=ssl.SSLError("handshake failure")):
            rtls = hc.check(t_tls, "ua")
        self.assertEqual((rtls.kind, rtls.fail_stage), ("ssl", "TLS"))
        self.assertIsNotNone(rtls.timings.tcp_ms)
        self.assertIsNone(rtls.timings.tls_ms)
        fake_sock.close.assert_called()

        # TLS handshake timeout is classified as TLS stage with dedicated diagnosis
        with mock.patch("socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.10", 443))]), \
                mock.patch("socket.socket", return_value=fake_sock), \
                mock.patch.object(ssl.SSLContext, "wrap_socket", side_effect=TimeoutError("timed out")):
            rtls_to = hc.check(t_tls, "ua")
        self.assertEqual((rtls_to.kind, rtls_to.fail_stage), ("connect_timeout", "TLS"))
        cause, evidence = hc.diagnose(rtls_to, hc.Probe(443, "ok", "open", 10))
        self.assertIn("TLS 핸드셰이크", cause)
        self.assertTrue(any("TLS 협상 중 타임아웃" in e for e in evidence))

    def test_rate_limit_up_clears_fail_stage(self):
        t = self.targets([{"name": "rl", "url": self.base + "/ratelimit"}])[0]
        with mock.patch.object(hc.time, "sleep"):
            r = hc.check(t, "ua")
        self.assertTrue(r.ok)
        self.assertTrue(r.rate_limited)
        self.assertEqual(r.fail_stage, "")

    def test_report_includes_fail_stage_and_timings(self):
        t_ok, t_bad = self.targets([
            {"name": "ok", "url": self.base + "/ok"},
            {"name": "bad", "url": self.base + "/fail"},
        ])
        results = [hc.check(t_ok, "ua"), hc.check(t_bad, "ua")]
        hc.explain_failures(results)
        state = {"version": 1, "targets": {}}
        events = hc.apply_results(state, results, 1_700_000_000)
        payload = hc.build_report(results, events, state, 1_700_000_000, None)
        ok_item, bad_item = payload["results"]
        self.assertIsNone(ok_item["fail_stage"])
        self.assertIsNotNone(ok_item["timings"])
        self.assertEqual(ok_item["timings"]["resolved_ips"], ["127.0.0.1"])
        self.assertEqual(bad_item["fail_stage"], "HTTP")
        self.assertIsNotNone(bad_item["timings"]["ttfb_ms"])


class GroupingTests(Base):
    """Automatic grouping by server IP, /24 subnet, and root domain (Layout A)."""

    T0 = 1795829425  # 2026-11-28 10:30:25 KST

    def _res(self, t, ok=False, status=None, kind="connect_timeout", fail_stage="",
             cause="🔌 서버 꺼짐 또는 네트워크 단절 추정", ips=None, elapsed=15000):
        timings = hc.StageTimings(
            is_https=t.url.startswith("https://"),
            dns_ms=12 if ips else None,
            tcp_ms=25 if (ok or fail_stage in ("TLS", "TTFB", "HTTP", "BODY")) else None,
            tls_ms=40 if (t.url.startswith("https://") and (ok or fail_stage in ("TTFB", "HTTP", "BODY"))) else None,
            ttfb_ms=80 if (ok or fail_stage in ("HTTP", "BODY")) else None,
            resolved_ips=list(ips or []),
        )
        return hc.Result(
            t, ok, status, elapsed, "" if ok else "err", 1 if ok else 3,
            kind="" if ok else kind, cause="" if ok else cause,
            fail_stage="" if ok else fail_stage, timings=timings,
        )

    def test_same_ip_consolidated_all_down(self):
        ts = self.targets([
            {"name": "a", "url": "https://api.example.com/health"},
            {"name": "b", "url": "https://www.example.com/"},
            {"name": "c", "url": "https://admin.example.com/"},
        ])
        results = [self._res(t, ok=False, fail_stage="TCP", ips=["203.0.113.10"]) for t in ts]
        events = [hc.Event("down", r, self.T0) for r in results]
        with mock.patch.dict(os.environ, {"ALERT_TIMEZONE": "Asia/Seoul"}):
            msg = hc.build_messages(events, self.T0, all_results=results)[0]
        self.assertIn("🖥️ <b>203.0.113.10</b> · 3/3 전체 장애 (동일 서버)", msg)
        self.assertIn("• 구간: DNS ✅ → TCP ❌ (15s 타임아웃)", msg)
        self.assertIn("• 원인: 🔌 서버 꺼짐 또는 네트워크 단절 추정 · 연결 타임아웃", msg)
        self.assertIn("├ <a href=\"https://api.example.com/health\">api.example.com/health</a>  (<code>-</code>)", msg)
        self.assertIn("└ <a href=\"https://admin.example.com/\">admin.example.com</a>  (<code>-</code>)", msg)

    def test_same_ip_mixed_causes_not_consolidated(self):
        t1, t2 = self.targets([
            {"name": "a", "url": "https://api.example.com/health"},
            {"name": "b", "url": "https://admin.example.com/"},
        ])
        r1 = self._res(t1, ok=False, status=503, kind="http", fail_stage="HTTP",
                       cause="⚙️ 서비스 일시 중단", ips=["203.0.113.10"])
        r2 = self._res(t2, ok=False, status=None, kind="read_timeout", fail_stage="TTFB",
                       cause="🐢 응답 지연 (서버는 켜져 있음)", ips=["203.0.113.10"])
        events = [hc.Event("down", r1, self.T0), hc.Event("down", r2, self.T0)]
        msg = hc.build_messages(events, self.T0, all_results=[r1, r2])[0]
        self.assertIn("🖥️ <b>203.0.113.10</b> · 2/2 전체 장애 (동일 서버)", msg)
        self.assertIn("🔴 <b><a href=\"https://api.example.com/health\">api.example.com/health</a></b>", msg)
        self.assertIn("🔴 <b><a href=\"https://admin.example.com/\">admin.example.com</a></b>", msg)
        self.assertIn("HTTP ❌ (503)", msg)
        self.assertIn("TTFB ❌ (15s 타임아웃)", msg)

    def test_same_ip_partial_outage_shows_healthy_count(self):
        ts = self.targets([
            {"name": "a", "url": "https://api.example.com/health"},
            {"name": "b", "url": "https://www.example.com/"},
            {"name": "c", "url": "https://admin.example.com/"},
        ])
        r1 = self._res(ts[0], ok=False, status=503, kind="http", fail_stage="HTTP",
                       cause="⚙️ 서비스 일시 중단", ips=["203.0.113.10"])
        r2 = self._res(ts[1], ok=True, status=200, ips=["203.0.113.10"], elapsed=150)
        r3 = self._res(ts[2], ok=True, status=200, ips=["203.0.113.10"], elapsed=180)
        msg = hc.build_messages([hc.Event("down", r1, self.T0)], self.T0, all_results=[r1, r2, r3])[0]
        self.assertIn("🖥️ <b>203.0.113.10</b> · 1/3 일부 장애 (2건 정상)", msg)
        self.assertIn("🔴 <b><a href=\"https://api.example.com/health\">api.example.com/health</a></b>", msg)

    def test_same_subnet_grouping_all_and_partial(self):
        t1, t2 = self.targets([
            {"name": "nsinfo", "url": "https://www.nsinfo.go.kr/"},
            {"name": "kins", "url": "https://www.kins.re.kr/"},
        ])
        r1 = self._res(t1, ok=False, fail_stage="TCP", ips=["210.218.197.121"])
        r2_ok = self._res(t2, ok=True, status=200, ips=["210.218.197.132"], elapsed=120)
        partial = hc.build_messages([hc.Event("down", r1, self.T0)], self.T0, all_results=[r1, r2_ok])[0]
        self.assertIn("🌐 <b>210.218.197.0/24</b> · 1/2 일부 장애 (1건 정상)", partial)

        r2_down = self._res(t2, ok=False, fail_stage="TCP", ips=["210.218.197.132"])
        full = hc.build_messages([hc.Event("down", r1, self.T0), hc.Event("down", r2_down, self.T0)],
                                 self.T0, all_results=[r1, r2_down])[0]
        self.assertIn("🌐 <b>210.218.197.0/24</b> · 2/2 전체 장애 (동일 대역)", full)
        self.assertIn("nsinfo.go.kr", full)
        self.assertIn("kins.re.kr", full)

    def test_dns_failure_groups_by_root_domain_with_multi_suffix(self):
        t1, t2 = self.targets([
            {"name": "portal", "url": "https://www.nsinfo.go.kr/"},
            {"name": "api", "url": "https://api.nsinfo.go.kr/"},
        ])
        r1 = self._res(t1, ok=False, kind="dns", fail_stage="DNS", cause="🌐 DNS 문제", ips=[])
        r2 = self._res(t2, ok=False, kind="dns", fail_stage="DNS", cause="🌐 DNS 문제", ips=[])
        msg = hc.build_messages([hc.Event("down", r1, self.T0), hc.Event("down", r2, self.T0)],
                                self.T0, all_results=[r1, r2])[0]
        self.assertIn("🌐 <b>nsinfo.go.kr</b> · 2/2 전체 장애 (동일 도메인)", msg)
        self.assertIn("• 구간: DNS ❌ (DNS 조회 실패)", msg)

    def test_show_url_false_never_grouped_with_ip_or_host(self):
        t1, t2 = self.targets([
            {"name": "secret-a", "url": "https://secret.example.com/a", "show_url": False},
            {"name": "secret-b", "url": "https://secret.example.com/b", "show_url": False},
        ])
        r1 = self._res(t1, ok=False, fail_stage="TCP", ips=["198.51.100.5"])
        r2 = self._res(t2, ok=False, fail_stage="TCP", ips=["198.51.100.5"])
        msg = hc.build_messages([hc.Event("down", r1, self.T0), hc.Event("down", r2, self.T0)],
                                self.T0, all_results=[r1, r2])[0]
        self.assertNotIn("198.51.100.5", msg)
        self.assertNotIn("secret.example.com", msg)
        self.assertIn("🔴 <b>secret-a</b>", msg)
        self.assertIn("🔴 <b>secret-b</b>", msg)

    def test_grouped_recovery_message(self):
        t1, t2 = self.targets([
            {"name": "a", "url": "https://api.example.com/health"},
            {"name": "b", "url": "https://www.example.com/"},
        ])
        r1 = self._res(t1, ok=True, status=200, ips=["203.0.113.10"], elapsed=180)
        r2 = self._res(t2, ok=True, status=200, ips=["203.0.113.10"], elapsed=220)
        same_dur = hc.build_messages(
            [hc.Event("recovered", r1, self.T0), hc.Event("recovered", r2, self.T0)],
            self.T0 + 300, all_results=[r1, r2],
        )[0]
        self.assertIn("🖥️ <b>203.0.113.10</b> · 2건 복구\n", same_dur)
        self.assertNotIn("장애 ", same_dur)
        self.assertIn("├ ✅ <code>200 0.2s</code>", same_dur)
        self.assertIn("└ ✅ <code>200 0.2s</code>", same_dur)

        diff_dur = hc.build_messages(
            [hc.Event("recovered", r1, self.T0), hc.Event("recovered", r2, self.T0 - 600)],
            self.T0 + 300, all_results=[r1, r2],
        )[0]
        self.assertIn("🖥️ <b>203.0.113.10</b> · 2건 복구\n", diff_dur)
        self.assertNotIn("장애 ", diff_dur)
        self.assertIn("├ ✅ <code>200 0.2s</code>", diff_dur)
        self.assertIn("└ ✅ <code>200 0.2s</code>", diff_dur)

    def test_large_consolidated_group_splits_cleanly(self):
        ts = self.targets([{"name": f"t{i}", "url": f"https://s{i}.example.com/" + "x" * 70} for i in range(60)])
        results = [self._res(t, ok=False, fail_stage="TCP", ips=["203.0.113.10"]) for t in ts]
        events = [hc.Event("down", r, self.T0) for r in results]
        msgs = hc.build_messages(events, self.T0, all_results=results)
        self.assertGreater(len(msgs), 1)
        for m in msgs:
            self.assertLessEqual(len(m), hc.TELEGRAM_MAX_LEN)
            self.assertEqual(m.count("<b>"), m.count("</b>"))
            self.assertEqual(m.count("<code>"), m.count("</code>"))
            self.assertIn("203.0.113.10", m)
        joined = "\n".join(msgs)
        for i in range(60):
            self.assertIn(f"https://s{i}.example.com/", joined)


if __name__ == "__main__":
    unittest.main()
