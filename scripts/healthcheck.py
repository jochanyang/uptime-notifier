#!/usr/bin/env python3
"""Periodic health checker with Telegram alerts.

Designed to run in GitHub Actions on a PUBLIC repository:
- Targets (URLs, headers, params, bodies) come from a secret (TARGETS_JSON),
  never from a committed file.
- URLs and other sensitive values are never written to stdout/stderr.
  On GitHub Actions they are additionally registered with ::add-mask::.
- State (up/down, consecutive failures) is stored in a small JSON file that
  contains only HMAC-hashed target keys, counters and timestamps, so it is
  safe even if the cache that stores it is read by someone else.

Only the Python standard library is used.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import html
import json
import os
import re
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Any

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore

STATE_VERSION = 1
ALLOWED_METHODS = {"HEAD", "GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"}
DEFAULTS: dict[str, Any] = {
    "method": "GET",
    "timeout": 15,
    "retries": 2,
    "retry_delay": 3,
    "expected_status": ["200-399"],
    "follow_redirects": True,
    "verify_ssl": True,
    "alert_after": 1,
    "reminder_minutes": 0,
    "show_url": True,
    "treat_429_as": "up",
    "enabled": True,
}
TELEGRAM_MAX_LEN = 4000
IN_ACTIONS = os.environ.get("GITHUB_ACTIONS") == "true"


class ConfigError(Exception):
    pass


# --------------------------------------------------------------------------
# Redaction / masking
# --------------------------------------------------------------------------

class Redactor:
    """Collects sensitive strings and removes them from anything we log."""

    def __init__(self) -> None:
        self._values: set[str] = set()

    def add(self, value: Any) -> None:
        if value is None:
            return
        if isinstance(value, (dict, list)):
            items = value.values() if isinstance(value, dict) else value
            for v in items:
                self.add(v)
            return
        text = str(value)
        if len(text) < 4:  # too short to be meaningful, and masking it would wreck logs
            return
        for part in text.splitlines():
            part = part.strip()
            if len(part) >= 4 and part not in self._values:
                self._values.add(part)
                if IN_ACTIONS:
                    # Tells the runner to replace this value with *** in all later output.
                    print(f"::add-mask::{part}", flush=True)

    def add_url(self, url: str) -> None:
        self.add(url)
        try:
            parsed = urllib.parse.urlsplit(url)
        except ValueError:
            return
        self.add(parsed.hostname)
        self.add(parsed.netloc)
        if parsed.path and parsed.path != "/":
            self.add(parsed.path)
        for _, v in urllib.parse.parse_qsl(parsed.query, keep_blank_values=False):
            self.add(v)

    def clean(self, text: str) -> str:
        # Longest first so that a URL is removed before its hostname.
        for value in sorted(self._values, key=len, reverse=True):
            text = text.replace(value, "***")
        return text


REDACT = Redactor()


def log(msg: str) -> None:
    print(REDACT.clean(msg), flush=True)


def warn(msg: str) -> None:
    msg = REDACT.clean(msg)
    if IN_ACTIONS:
        print(f"::warning::{msg}", flush=True)
    else:
        print(f"WARNING: {msg}", file=sys.stderr, flush=True)


def error(msg: str) -> None:
    msg = REDACT.clean(msg)
    if IN_ACTIONS:
        print(f"::error::{msg}", flush=True)
    else:
        print(f"ERROR: {msg}", file=sys.stderr, flush=True)


# --------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------

@dataclass
class Target:
    name: str
    url: str
    method: str
    params: dict[str, Any]
    headers: dict[str, str]
    body: bytes | None
    expected_status: list[tuple[int, int]]
    expected_body_contains: str | None
    max_response_ms: int | None
    timeout: float
    retries: int
    retry_delay: float
    follow_redirects: bool
    verify_ssl: bool
    alert_after: int
    reminder_minutes: int
    show_url: bool
    treat_429_as: str = "up"
    key: str = ""

    def full_url(self) -> str:
        if not self.params:
            return self.url
        parts = urllib.parse.urlsplit(self.url)
        extra = urllib.parse.urlencode(self.params, doseq=True)
        query = f"{parts.query}&{extra}" if parts.query else extra
        return urllib.parse.urlunsplit(parts._replace(query=query))


def parse_status_spec(spec: Any) -> list[tuple[int, int]]:
    """Accepts 200, "200", "2xx", "200-299" or a list of those."""
    items = spec if isinstance(spec, list) else [spec]
    ranges: list[tuple[int, int]] = []
    for item in items:
        s = str(item).strip().lower()
        if re.fullmatch(r"\d{3}", s):
            ranges.append((int(s), int(s)))
        elif re.fullmatch(r"[1-5]xx", s):
            base = int(s[0]) * 100
            ranges.append((base, base + 99))
        elif re.fullmatch(r"\d{3}\s*-\s*\d{3}", s):
            lo, hi = (int(x) for x in s.split("-"))
            ranges.append((min(lo, hi), max(lo, hi)))
        else:
            raise ConfigError(f"invalid expected_status value: {item!r}")
    if not ranges:
        raise ConfigError("expected_status must not be empty")
    return ranges


def _as_int(value: Any, field_name: str, name: str, minimum: int = 0) -> int:
    try:
        v = int(value)
    except (TypeError, ValueError):
        raise ConfigError(f"target '{name}': {field_name} must be an integer") from None
    if v < minimum:
        raise ConfigError(f"target '{name}': {field_name} must be >= {minimum}")
    return v


def build_target(raw: dict[str, Any], defaults: dict[str, Any], index: int) -> Target | None:
    if not isinstance(raw, dict):
        raise ConfigError(f"target #{index + 1} must be an object")
    merged = {**DEFAULTS, **defaults, **raw}
    # headers from defaults and target are merged, not replaced
    merged["headers"] = {**(defaults.get("headers") or {}), **(raw.get("headers") or {})}

    name = str(merged.get("name") or f"target-{index + 1}").strip()
    url = merged.get("url")
    if not url or not isinstance(url, str):
        raise ConfigError(f"target '{name}': url is required")
    if not re.match(r"^https?://", url, re.IGNORECASE):
        raise ConfigError(f"target '{name}': url must start with http:// or https://")

    # Register secrets for masking as early as possible.
    REDACT.add_url(url)
    REDACT.add(merged.get("headers"))
    REDACT.add(merged.get("params"))

    if not merged.get("enabled", True):
        return None

    method = str(merged.get("method", "GET")).upper()
    if method not in ALLOWED_METHODS:
        raise ConfigError(f"target '{name}': unsupported method {method}")

    params = merged.get("params") or {}
    if not isinstance(params, dict):
        raise ConfigError(f"target '{name}': params must be an object")

    headers = {str(k): str(v) for k, v in (merged.get("headers") or {}).items()}

    body: bytes | None = None
    body_fields = [k for k in ("json", "form", "body") if raw.get(k) is not None]
    if len(body_fields) > 1:
        raise ConfigError(f"target '{name}': use only one of json / form / body")
    if body_fields:
        if method in ("HEAD", "GET"):
            raise ConfigError(f"target '{name}': {method} requests cannot have a body (use params)")
        kind = body_fields[0]
        value = raw[kind]
        REDACT.add(value)
        lower_headers = {k.lower() for k in headers}
        if kind == "json":
            body = json.dumps(value, ensure_ascii=False).encode("utf-8")
            if "content-type" not in lower_headers:
                headers["Content-Type"] = "application/json"
        elif kind == "form":
            if not isinstance(value, dict):
                raise ConfigError(f"target '{name}': form must be an object")
            body = urllib.parse.urlencode(value, doseq=True).encode("utf-8")
            if "content-type" not in lower_headers:
                headers["Content-Type"] = "application/x-www-form-urlencoded"
        else:
            body = str(value).encode("utf-8")

    contains = merged.get("expected_body_contains")
    if contains is not None and method == "HEAD":
        raise ConfigError(f"target '{name}': expected_body_contains cannot be used with HEAD")

    max_ms = merged.get("max_response_ms")
    try:
        timeout = float(merged.get("timeout"))
        retry_delay = float(merged.get("retry_delay"))
    except (TypeError, ValueError):
        raise ConfigError(f"target '{name}': timeout / retry_delay must be numbers") from None
    if timeout <= 0:
        raise ConfigError(f"target '{name}': timeout must be > 0")

    return Target(
        name=name,
        url=url,
        method=method,
        params=params,
        headers=headers,
        body=body,
        expected_status=parse_status_spec(merged.get("expected_status")),
        expected_body_contains=str(contains) if contains is not None else None,
        max_response_ms=_as_int(max_ms, "max_response_ms", name, 1) if max_ms is not None else None,
        timeout=timeout,
        retries=_as_int(merged.get("retries"), "retries", name),
        retry_delay=max(retry_delay, 0.0),
        follow_redirects=bool(merged.get("follow_redirects")),
        verify_ssl=bool(merged.get("verify_ssl")),
        alert_after=_as_int(merged.get("alert_after"), "alert_after", name, 1),
        reminder_minutes=_as_int(merged.get("reminder_minutes"), "reminder_minutes", name),
        show_url=bool(merged.get("show_url", True)),
        treat_429_as=_treat_429(merged.get("treat_429_as"), name),
    )


def _treat_429(value: Any, name: str) -> str:
    v = str(value if value is not None else "up").strip().lower()
    if v not in ("up", "down"):
        raise ConfigError(f"target '{name}': treat_429_as must be \"up\" or \"down\"")
    return v


def load_targets(raw_text: str, key_secret: str) -> list[Target]:
    if not raw_text or not raw_text.strip():
        raise ConfigError("TARGETS_JSON is empty")
    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        # The message only contains position info, never the content.
        raise ConfigError(f"TARGETS_JSON is not valid JSON (line {exc.lineno}, column {exc.colno})") from None

    if isinstance(data, list):
        defaults, raw_targets = {}, data
    elif isinstance(data, dict):
        defaults = data.get("defaults") or {}
        raw_targets = data.get("targets")
        if not isinstance(defaults, dict):
            raise ConfigError("'defaults' must be an object")
    else:
        raise ConfigError("TARGETS_JSON must be a list or an object with 'targets'")
    if not isinstance(raw_targets, list) or not raw_targets:
        raise ConfigError("no targets defined")

    # First pass: register every URL for masking before anything can be logged.
    for raw in raw_targets:
        if isinstance(raw, dict) and isinstance(raw.get("url"), str):
            REDACT.add_url(raw["url"])

    targets: list[Target] = []
    names: set[str] = set()
    for i, raw in enumerate(raw_targets):
        t = build_target(raw, defaults, i)
        if t is None:
            continue
        if t.name in names:
            raise ConfigError(f"duplicate target name '{t.name}'")
        names.add(t.name)
        t.key = target_key(t, key_secret)
        targets.append(t)
    if not targets:
        raise ConfigError("all targets are disabled")
    return targets


def target_key(t: Target, secret: str) -> str:
    material = f"{t.name}\n{t.method}\n{t.url}".encode("utf-8")
    if secret:
        return hmac.new(secret.encode("utf-8"), material, hashlib.sha256).hexdigest()[:24]
    return hashlib.sha256(material).hexdigest()[:24]


# --------------------------------------------------------------------------
# HTTP checks
# --------------------------------------------------------------------------

class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):  # type: ignore[override]
        return None


@dataclass
class Result:
    target: Target
    ok: bool
    status: int | None = None
    elapsed_ms: int | None = None
    error: str = ""  # may contain sensitive details: only goes to Telegram
    attempts: int = 0
    rate_limited: bool = False  # final answer was 429 Too Many Requests
    retry_after: float | None = None  # seconds, from the Retry-After header


def _status_ok(status: int, ranges: list[tuple[int, int]]) -> bool:
    return any(lo <= status <= hi for lo, hi in ranges)


def check_once(t: Target, user_agent: str) -> Result:
    headers = {"User-Agent": user_agent, **t.headers}
    req = urllib.request.Request(t.full_url(), data=t.body, headers=headers, method=t.method)

    handlers: list[urllib.request.BaseHandler] = []
    ctx = ssl.create_default_context()
    if not t.verify_ssl:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    handlers.append(urllib.request.HTTPSHandler(context=ctx))
    if not t.follow_redirects:
        handlers.append(_NoRedirect())
    opener = urllib.request.build_opener(*handlers)

    start = time.monotonic()
    status: int | None = None
    body = b""
    retry_after: float | None = None
    try:
        with opener.open(req, timeout=t.timeout) as resp:
            status = resp.status
            if t.expected_body_contains is not None:
                body = resp.read(2 * 1024 * 1024)
    except urllib.error.HTTPError as exc:  # non-2xx: still a valid HTTP response
        status = exc.code
        if status == 429:
            retry_after = _parse_retry_after(exc.headers.get("Retry-After") if exc.headers else None)
        if t.expected_body_contains is not None:
            try:
                body = exc.read(2 * 1024 * 1024)
            except Exception:
                body = b""
    except urllib.error.URLError as exc:
        reason = exc.reason
        return Result(t, False, None, _ms(start), f"connection error: {reason}")
    except TimeoutError:
        return Result(t, False, None, _ms(start), f"timeout after {t.timeout:g}s")
    except (ssl.SSLError, OSError) as exc:
        return Result(t, False, None, _ms(start), f"{type(exc).__name__}: {exc}")
    except Exception as exc:  # defensive: never crash the whole run
        return Result(t, False, None, _ms(start), f"{type(exc).__name__}: {exc}")

    elapsed = _ms(start)
    if status == 429 and not _status_ok(status, t.expected_status):
        # The server is alive but throttling us. Whether that counts as up is
        # decided in check() after retries.
        return Result(t, False, status, elapsed, "rate limited (HTTP 429)",
                      rate_limited=True, retry_after=retry_after)
    if not _status_ok(status, t.expected_status):
        return Result(t, False, status, elapsed, f"unexpected status {status}")
    if t.expected_body_contains is not None:
        text = body.decode("utf-8", errors="replace")
        if t.expected_body_contains not in text:
            return Result(t, False, status, elapsed, "expected text not found in response body")
    if t.max_response_ms is not None and elapsed > t.max_response_ms:
        return Result(t, False, status, elapsed, f"slow response: {elapsed}ms > {t.max_response_ms}ms")
    return Result(t, True, status, elapsed)


def _ms(start: float) -> int:
    return int((time.monotonic() - start) * 1000)


MAX_RETRY_AFTER = 30.0  # seconds; keeps a run short even if a server asks for more


def _parse_retry_after(value: str | None) -> float | None:
    if not value:
        return None
    value = value.strip()
    if value.isdigit():
        return float(value)
    try:
        from email.utils import parsedate_to_datetime
        when = parsedate_to_datetime(value)
        return max((when - datetime.now(timezone.utc)).total_seconds(), 0.0)
    except (TypeError, ValueError, IndexError, OverflowError):
        return None


def check(t: Target, user_agent: str) -> Result:
    result = Result(t, False)
    for attempt in range(1, t.retries + 2):
        result = check_once(t, user_agent)
        result.attempts = attempt
        if result.ok:
            return result
        if attempt <= t.retries:
            delay = t.retry_delay
            if result.rate_limited and result.retry_after is not None:
                delay = max(delay, min(result.retry_after, MAX_RETRY_AFTER))
            time.sleep(delay)
    if result.rate_limited and t.treat_429_as == "up":
        # Still 429 after retries: the service answered, it is just throttling.
        result.ok = True
    return result


# --------------------------------------------------------------------------
# State
# --------------------------------------------------------------------------

def load_state(path: str) -> dict[str, Any]:
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict) and data.get("version") == STATE_VERSION:
            data.setdefault("targets", {})
            return data
    except FileNotFoundError:
        pass
    except (OSError, json.JSONDecodeError):
        warn("state file is unreadable, starting fresh")
    return {"version": STATE_VERSION, "targets": {}}


def save_state(path: str, state: dict[str, Any]) -> None:
    directory = os.path.dirname(path)
    if directory:
        os.makedirs(directory, exist_ok=True)
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, sort_keys=True)
    os.replace(tmp, path)


@dataclass
class Event:
    kind: str  # "down" | "still_down" | "recovered"
    result: Result
    down_since: float | None = None


def apply_results(state: dict[str, Any], results: list[Result], now: float) -> list[Event]:
    events: list[Event] = []
    targets_state: dict[str, Any] = state["targets"]
    active_keys = set()

    for r in results:
        t = r.target
        active_keys.add(t.key)
        s = targets_state.get(t.key) or {"status": "up", "fail_count": 0}
        s["last_check"] = int(now)

        if r.ok:
            if s.get("status") == "down":
                events.append(Event("recovered", r, s.get("down_since")))
            s.update(status="up", fail_count=0)
            s.pop("down_since", None)
            s.pop("last_alert", None)
        else:
            s["fail_count"] = int(s.get("fail_count", 0)) + 1
            if s.get("status") != "down":
                s.setdefault("first_fail", int(now))
                if s["fail_count"] >= t.alert_after:
                    s["status"] = "down"
                    s["down_since"] = s.pop("first_fail", int(now))
                    s["last_alert"] = int(now)
                    events.append(Event("down", r, s["down_since"]))
            elif t.reminder_minutes > 0:
                last = s.get("last_alert", s.get("down_since", now))
                interval = t.reminder_minutes * 60
                # Scheduled runs drift by a few minutes; don't skip a whole cycle because of it.
                tolerance = min(300, interval * 0.1)
                if now - last >= interval - tolerance:
                    s["last_alert"] = int(now)
                    events.append(Event("still_down", r, s.get("down_since")))
        if r.ok:
            s.pop("first_fail", None)
        targets_state[t.key] = s

    # Forget targets that were removed from the config.
    for key in list(targets_state):
        if key not in active_keys:
            del targets_state[key]
    return events


# --------------------------------------------------------------------------
# Telegram
# --------------------------------------------------------------------------

def _tz():
    name = os.environ.get("ALERT_TIMEZONE") or "Asia/Seoul"
    if ZoneInfo is None:
        return timezone.utc
    try:
        return ZoneInfo(name)
    except Exception:
        return timezone.utc


def fmt_time(ts: float | None) -> str:
    if ts is None:
        return "-"
    return datetime.fromtimestamp(ts, _tz()).strftime("%Y-%m-%d %H:%M:%S")


def fmt_duration(seconds: float) -> str:
    seconds = int(max(seconds, 0))
    d, rem = divmod(seconds, 86400)
    h, rem = divmod(rem, 3600)
    m, s = divmod(rem, 60)
    parts = []
    if d:
        parts.append(f"{d}일")
    if h:
        parts.append(f"{h}시간")
    if m:
        parts.append(f"{m}분")
    if not parts:
        parts.append(f"{s}초")
    return " ".join(parts)


def _target_label(t: Target) -> str:
    # Full URL goes only to the private Telegram chat, never to the Actions log.
    if t.show_url:
        return f"URL: {html.escape(t.full_url())}"
    return f"대상: {html.escape(t.name)}"


def _status_text(r: Result) -> str:
    if r.status is not None:
        text = f"http code : {r.status}"
        if r.ok and r.rate_limited:
            text += " (rate limited)"
        elif not r.ok and r.error and not r.error.startswith("unexpected status") and not r.rate_limited:
            text += f" ({html.escape(r.error)})"  # e.g. body check or slow response
        return text
    return f"오류 : {html.escape(r.error or 'unknown')}"


def _duration_suffix(ev: Event, now: float) -> str:
    if ev.down_since is None:
        return ""
    if ev.kind == "recovered":
        return f" · 장애 시간: {fmt_duration(now - ev.down_since)}"
    if ev.kind == "still_down":
        return f" · 지속 시간: {fmt_duration(now - ev.down_since)}"
    return ""


# Order in which kinds appear, with (single-kind title, time label, mixed-section title).
_KINDS = {
    "down": ("💀 헬스체크 비정상 감지!", "발생 시각", "💀 비정상"),
    "still_down": ("⚠️ 헬스체크 비정상 지속!", "확인 시각", "⚠️ 비정상 지속"),
    "recovered": ("✅ 헬스체크 정상 복구!", "복구 시각", "✅ 복구"),
}


def _pack(header: str, entries: list[tuple[str | None, str]], limit: int) -> list[str]:
    """Join entries under a header, splitting into several messages if needed.

    entries are (section title or None, item text). A new section starts after a
    blank line; items of the same section follow on consecutive lines. A
    continuation message repeats the header with "(계속)" and the section title.
    """
    start = object()

    def piece_for(section: str | None, text: str, new_section: bool) -> str:
        if new_section:
            return "\n\n" + (f"{section}\n" if section else "") + text
        return "\n" + text

    messages: list[str] = []
    cur, cur_section, has_items = header, start, False
    for section, text in entries:
        piece = piece_for(section, text, section != cur_section)
        if has_items and len(cur) + len(piece) > limit:
            messages.append(cur)
            cur, cur_section, has_items = header + " (계속)", start, False
            piece = piece_for(section, text, True)
        if len(cur) + len(piece) > limit:  # a single huge item: truncate it
            piece = piece[: max(limit - len(cur) - 1, 0)] + "…"
        cur += piece
        cur_section, has_items = section, True
    messages.append(cur)
    return messages


def build_messages(events: list[Event], now: float, run_url: str | None = None,
                   limit: int = TELEGRAM_MAX_LEN) -> list[str]:
    """One combined Telegram message per run (split only if it gets too long)."""
    if not events:
        return []
    by_kind: dict[str, list[Event]] = {k: [] for k in _KINDS}
    for e in events:
        by_kind[e.kind].append(e)
    kinds = [k for k in _KINDS if by_kind[k]]

    if len(kinds) == 1:
        kind = kinds[0]
        group = by_kind[kind]
        title, time_label, _ = _KINDS[kind]
        if kind == "down":
            when = min((e.down_since or now) for e in group)
        else:
            when = now
        header = f"{title} ({len(group)}건)\n• {time_label}: {fmt_time(when)}"
        entries = [
            (None, f"{i}) {_target_label(e.result.target)}\n   {_status_text(e.result)}{_duration_suffix(e, now)}")
            for i, e in enumerate(group, 1)
        ]
        return _pack(header, entries, limit)

    header = f"📋 헬스체크 결과 ({fmt_time(now)})"
    entries = []
    for kind in kinds:
        group = by_kind[kind]
        section = f"{_KINDS[kind][2]} ({len(group)}건)"
        for e in group:
            entries.append((section, f"• {_target_label(e.result.target)}\n  {_status_text(e.result)}{_duration_suffix(e, now)}"))
    return _pack(header, entries, limit)


# --------------------------------------------------------------------------
# Periodic / manual status summary
# --------------------------------------------------------------------------

DEFAULT_SUMMARY_HOURS = "9,17"
SUMMARY_WINDOW_HOURS = 2  # a run up to this long after the slot still counts (schedule delays)


def parse_summary_hours(raw: str | None) -> list[int]:
    """'9,17' -> [9, 17]. Empty/None uses the default; 'off' or 'none' disables."""
    raw = DEFAULT_SUMMARY_HOURS if raw is None or not raw.strip() else raw
    if raw.strip().lower() in ("off", "none", "-"):
        return []
    hours: list[int] = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        if not part.isdigit() or not 0 <= int(part) <= 23:
            raise ConfigError(f"SUMMARY_HOURS has an invalid hour: {part!r} (use 0-23, e.g. 9,17)")
        hours.append(int(part))
    return sorted(set(hours))


def due_summary_slot(state: dict[str, Any], now: float, hours: list[int]) -> str | None:
    """Return the slot key (e.g. '2026-11-28 09') whose summary is due now, if any."""
    local = datetime.fromtimestamp(now, _tz())
    sent = set(state.get("summary_sent") or [])
    for h in hours:
        today = local.replace(hour=h, minute=0, second=0, microsecond=0)
        for start in (today, today - timedelta(days=1)):
            if start <= local < start + timedelta(hours=SUMMARY_WINDOW_HOURS):
                key = start.strftime("%Y-%m-%d %H")
                if key not in sent:
                    return key
    return None


def mark_summary_sent(state: dict[str, Any], key: str) -> None:
    sent = [k for k in (state.get("summary_sent") or []) if k != key]
    state["summary_sent"] = (sent + [key])[-20:]


def build_summary(results: list[Result], now: float, limit: int = TELEGRAM_MAX_LEN) -> list[str]:
    total = len(results)
    up = sum(1 for r in results if r.ok)
    if up == total:
        title = f"✅ 헬스체크 정상 ({up}/{total})"
    else:
        title = f"⚠️ 헬스체크 상태: 비정상 {total - up}건 ({up}/{total} 정상)"
    header = f"{title}\n• 확인 시각: {fmt_time(now)}"
    entries = []
    for i, r in enumerate(results, 1):
        if r.ok and not r.rate_limited:
            status = f"http code : {r.status} · {r.elapsed_ms}ms"
        else:
            status = _status_text(r)
        icon = "✅" if r.ok else "💀"
        entries.append((None, f"{i}) {icon} {_target_label(r.target)}\n   {status}"))
    return _pack(header, entries, limit)


# --------------------------------------------------------------------------
# Quiet hours (messages arrive without sound)
# --------------------------------------------------------------------------

DEFAULT_QUIET_HOURS = "22-8"          # Mon-Fri
DEFAULT_QUIET_HOURS_WEEKEND = "22-10"  # Sat-Sun


def parse_quiet_hours(raw: str | None, default: str, name: str) -> tuple[int, int] | None:
    """'22-8' -> (22, 8). Empty/None uses the default; 'off' or 'none' disables."""
    raw = default if raw is None or not raw.strip() else raw
    raw = raw.strip()
    if raw.lower() in ("off", "none", "-"):
        return None
    m = re.fullmatch(r"(\d{1,2})\s*-\s*(\d{1,2})", raw)
    if not m or not all(0 <= int(x) <= 23 for x in m.groups()):
        raise ConfigError(f"{name} is invalid: {raw!r} (use START-END hours 0-23, e.g. 22-8, or off)")
    start, end = int(m.group(1)), int(m.group(2))
    if start == end:
        return None
    return start, end


def is_quiet_time(now: float, weekday_rule: tuple[int, int] | None,
                  weekend_rule: tuple[int, int] | None) -> bool:
    """True if `now` (in ALERT_TIMEZONE) falls in quiet hours.

    The rule of the day the moment falls on decides: Fri 23:00 uses the weekday
    start (22), Sat 09:00 uses the weekend end (10), Mon 07:00 the weekday end (8).
    """
    local = datetime.fromtimestamp(now, _tz())
    rule = weekend_rule if local.weekday() >= 5 else weekday_rule
    if rule is None:
        return False
    start, end = rule
    h = local.hour
    if start < end:  # same-day window, e.g. 13-15
        return start <= h < end
    return h >= start or h < end  # crosses midnight, e.g. 22-8


def quiet_now(now: float) -> bool:
    try:
        weekday = parse_quiet_hours(os.environ.get("QUIET_HOURS"), DEFAULT_QUIET_HOURS, "QUIET_HOURS")
        weekend = parse_quiet_hours(os.environ.get("QUIET_HOURS_WEEKEND"),
                                    DEFAULT_QUIET_HOURS_WEEKEND, "QUIET_HOURS_WEEKEND")
    except ConfigError as exc:
        warn(f"{exc}; quiet hours disabled")
        return False
    return is_quiet_time(now, weekday, weekend)


def send_telegram(token: str, chat_id: str, text: str, thread_id: str | None = None,
                  silent: bool = False) -> None:
    api = f"https://api.telegram.org/bot{token}/sendMessage"
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": text,
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }
    if silent:
        payload["disable_notification"] = True
    if thread_id:
        payload["message_thread_id"] = int(thread_id)
    data = json.dumps(payload).encode("utf-8")
    last_err = ""
    for attempt in range(3):
        req = urllib.request.Request(api, data=data, headers={"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=15) as resp:
                body = json.loads(resp.read().decode("utf-8"))
                if body.get("ok"):
                    return
                last_err = str(body.get("description", "unknown error"))
        except urllib.error.HTTPError as exc:
            try:
                body = json.loads(exc.read().decode("utf-8"))
                last_err = f"HTTP {exc.code}: {body.get('description', '')}"
                retry_after = (body.get("parameters") or {}).get("retry_after")
                if exc.code == 429 and retry_after:
                    time.sleep(min(int(retry_after), 30))
                    continue
                if 400 <= exc.code < 500:
                    break  # bad token / chat id: retrying won't help
            except Exception:
                last_err = f"HTTP {exc.code}"
        except Exception as exc:
            last_err = f"{type(exc).__name__}: {exc}"
        time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"Telegram send failed: {last_err}")


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------

def write_summary(results: list[Result], events: list[Event]) -> None:
    path = os.environ.get("GITHUB_STEP_SUMMARY")
    if not path:
        return
    lines = ["## Health check", "", "| Target | Result | HTTP | Time | Attempts |", "|---|---|---|---|---|"]
    for r in results:
        icon = ("⚠️ 429" if r.rate_limited else "✅") if r.ok else "❌"
        lines.append(
            f"| {r.target.name} | {icon} | {r.status if r.status is not None else '-'} | "
            f"{r.elapsed_ms if r.elapsed_ms is not None else '-'}ms | {r.attempts} |"
        )
    if events:
        lines += ["", "Alerts sent: " + ", ".join(f"{e.kind}({e.result.target.name})" for e in events)]
    with open(path, "a", encoding="utf-8") as f:
        f.write(REDACT.clean("\n".join(lines)) + "\n")


# --------------------------------------------------------------------------
# Result report to an external API
# --------------------------------------------------------------------------

REPORT_MODES = ("always", "on_failure", "on_change")


def should_report(mode: str, results: list[Result], events: list[Event]) -> bool:
    if mode == "on_change":
        return bool(events)
    if mode == "on_failure":
        # any failed target, plus the run where things recover
        return any(not r.ok for r in results) or any(e.kind == "recovered" for e in events)
    return True  # always (default): every run is recorded


def build_report(results: list[Result], events: list[Event], state: dict[str, Any],
                 now: float, run_url: str | None) -> dict[str, Any]:
    event_by_key = {e.result.target.key: e.kind for e in events}
    items = []
    for r in results:
        t = r.target
        s = state["targets"].get(t.key, {})
        items.append({
            "name": t.name,
            "method": t.method,
            "url": t.url,
            "ok": r.ok,
            "status_code": r.status,
            "response_ms": r.elapsed_ms,
            "attempts": r.attempts,
            "error": (r.error or None) if not r.ok else None,
            "rate_limited": r.rate_limited,
            "state": s.get("status", "up"),
            "consecutive_failures": int(s.get("fail_count", 0)),
            "down_since": _iso(s.get("down_since")),
            "event": event_by_key.get(t.key),
        })
    down = sum(1 for r in results if not r.ok)
    return {
        "source": "uptime-notifier",
        "checked_at": _iso(now),
        "run_url": run_url,
        "summary": {"total": len(results), "up": len(results) - down, "down": down},
        "results": items,
    }


def _iso(ts: float | None) -> str | None:
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def parse_report_headers(raw: str) -> dict[str, str]:
    if not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError:
        raise ConfigError("REPORT_HEADERS must be a JSON object") from None
    if not isinstance(data, dict):
        raise ConfigError("REPORT_HEADERS must be a JSON object")
    headers = {str(k): str(v) for k, v in data.items()}
    REDACT.add(headers)
    return headers


def send_report(url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float = 15) -> None:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    all_headers = {"Content-Type": "application/json", "User-Agent": "uptime-notifier/1.0", **headers}
    last_err = ""
    for attempt in range(3):
        req = urllib.request.Request(url, data=data, headers=all_headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                if 200 <= resp.status < 300:
                    return
                last_err = f"HTTP {resp.status}"
        except urllib.error.HTTPError as exc:
            last_err = f"HTTP {exc.code}"
            if 400 <= exc.code < 500 and exc.code != 429:
                break  # auth/payload problem: retrying won't help
        except Exception as exc:
            last_err = type(exc).__name__
        time.sleep(2 * (attempt + 1))
    raise RuntimeError(f"report API failed: {last_err}")


def ping_heartbeat(url: str) -> None:
    """Optional dead man's switch (e.g. healthchecks.io): proves this monitor itself is running."""
    if not url:
        return
    REDACT.add_url(url)
    try:
        with urllib.request.urlopen(urllib.request.Request(url, method="GET"), timeout=10):
            pass
    except Exception as exc:
        warn(f"heartbeat ping failed: {type(exc).__name__}")


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description="Health check targets and alert via Telegram.")
    p.add_argument("--config", help="read targets from this JSON file instead of $TARGETS_JSON")
    p.add_argument("--state", default=os.environ.get("STATE_FILE", ".state/state.json"),
                   help="path of the state file (default: .state/state.json)")
    p.add_argument("--dry-run", action="store_true",
                   help="print the Telegram messages instead of sending them")
    p.add_argument("--test-message", action="store_true",
                   help="send a test message to Telegram and exit")
    p.add_argument("--fail-on-down", action="store_true",
                   help="exit with code 3 if any target is down")
    p.add_argument("--summary", action="store_true",
                   help="always send a status summary of every target (send_summary input)")
    p.add_argument("--workers", type=int, default=int(os.environ.get("CHECK_WORKERS", "8")))
    args = p.parse_args(argv)

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    thread_id = os.environ.get("TELEGRAM_THREAD_ID", "").strip() or None
    REDACT.add(token)
    REDACT.add(chat_id)

    if not args.dry_run and (not token or not chat_id):
        error("TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are required (or use --dry-run)")
        return 1

    run_url = None
    if IN_ACTIONS and os.environ.get("GITHUB_RUN_ID"):
        run_url = (f"{os.environ.get('GITHUB_SERVER_URL', 'https://github.com')}/"
                   f"{os.environ.get('GITHUB_REPOSITORY', '')}/actions/runs/{os.environ['GITHUB_RUN_ID']}")

    def deliver(messages: list[str]) -> bool:
        ok = True
        silent = bool(messages) and quiet_now(time.time())
        if silent:
            log("Quiet hours: sending Telegram messages without sound.")
        for m in messages:
            if args.dry_run:
                print("----- telegram message (dry-run, URL masked" + (", silent" if silent else "") + ") -----")
                print(REDACT.clean(m))
                continue
            try:
                send_telegram(token, chat_id, m, thread_id, silent=silent)
            except Exception as exc:
                error(str(exc))
                ok = False
        return ok

    if args.test_message:
        msg = f"✅ <b>uptime-notifier</b> 테스트 메시지입니다.\n🕒 {fmt_time(time.time())}"
        if not deliver([msg]):
            return 2
        log("Test message sent.")
        return 0

    try:
        if args.config:
            with open(args.config, encoding="utf-8") as f:
                raw = f.read()
        else:
            raw = os.environ.get("TARGETS_JSON", "")
        targets = load_targets(raw, token)
    except (ConfigError, OSError) as exc:
        error(f"config error: {exc}")
        return 1

    ua = os.environ.get("CHECK_USER_AGENT", "uptime-notifier/1.0 (+GitHub Actions)")
    log(f"Checking {len(targets)} target(s)...")
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        results = list(pool.map(lambda t: check(t, ua), targets))

    for r in results:
        if r.ok and r.rate_limited:
            log(f"  [UP]   {r.target.name}: HTTP 429 rate limited, counted as up (attempts: {r.attempts})")
        elif r.ok:
            log(f"  [UP]   {r.target.name}: HTTP {r.status} in {r.elapsed_ms}ms (attempts: {r.attempts})")
        else:
            # Error details may include hostnames; REDACT removes known values.
            log(f"  [DOWN] {r.target.name}: {r.error} (attempts: {r.attempts})")

    now = time.time()
    state = load_state(args.state)
    events = apply_results(state, results, now)
    messages = build_messages(events, now, run_url)

    summary_slot = None
    try:
        summary_hours = parse_summary_hours(os.environ.get("SUMMARY_HOURS"))
    except ConfigError as exc:
        warn(str(exc))
        summary_hours = []
    # A forced summary (--summary) also counts for the current slot, so the
    # next hourly run doesn't send the same "all OK" message again.
    summary_slot = due_summary_slot(state, now, summary_hours)
    if args.summary or summary_slot:
        messages += build_summary(results, now)
        log("Status summary: " + ("forced (--summary)" if args.summary else f"scheduled ({summary_slot}h)"))

    report_url = os.environ.get("REPORT_URL", "").strip()
    if report_url:
        REDACT.add_url(report_url)
        mode = (os.environ.get("REPORT_MODE") or "always").strip().lower()
        if mode not in REPORT_MODES:
            warn(f"unknown REPORT_MODE '{mode}', using always")
            mode = "always"
        if should_report(mode, results, events):
            payload = build_report(results, events, state, now, run_url)
            if args.dry_run:
                print("----- report payload (dry-run) -----")
                print(json.dumps(payload, ensure_ascii=False, indent=2))
            else:
                try:
                    headers = parse_report_headers(os.environ.get("REPORT_HEADERS", ""))
                    send_report(report_url, headers, payload)
                    log(f"Report sent ({mode}).")
                except Exception as exc:
                    # Telegram is the primary channel: a report failure only warns.
                    warn(str(exc))

    sent_ok = deliver(messages)
    if not sent_ok:
        # Do not persist transitions we failed to announce: next run retries the alert.
        error("alerts could not be delivered; state not updated")
        write_summary(results, [])
        return 2

    if summary_slot:
        mark_summary_sent(state, summary_slot)
    save_state(args.state, state)
    write_summary(results, events)
    down = sum(1 for r in results if not r.ok)
    log(f"Done: {len(results) - down} up, {down} down, {len(events)} alert(s).")
    if not args.dry_run:
        ping_heartbeat(os.environ.get("HEARTBEAT_URL", "").strip())
    if args.fail_on_down and down:
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
