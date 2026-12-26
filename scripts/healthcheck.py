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
import errno
import hashlib
import hmac
import html
import http.client
import ipaddress
import json
import os
import re
import socket
import ssl
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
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
    "retries": 1,
    "retry_delay": 3,
    "confirm_delay": 30,
    "expected_status": ["200-399", 401, 403],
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
    confirm_delay: float = 30.0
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
        confirm_delay = float(merged.get("confirm_delay"))
    except (TypeError, ValueError):
        raise ConfigError(f"target '{name}': timeout / retry_delay / confirm_delay must be numbers") from None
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
        confirm_delay=max(confirm_delay, 0.0),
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
class StageTimings:
    """Per-stage durations (ms) collected during an HTTP/HTTPS request."""
    is_https: bool = False
    dns_ms: int | None = None
    tcp_ms: int | None = None
    tls_ms: int | None = None
    ttfb_ms: int | None = None
    transfer_ms: int | None = None
    tls_proto: str | None = None
    resolved_ips: list[str] = field(default_factory=list)
    failed_at: str | None = None


@dataclass
class Probe:
    """Low-level reachability of the target's host, used only to explain a failure."""
    port: int
    dns: str  # "ok" | "fail"
    tcp: str  # "open" | "refused" | "timeout" | "unreachable" | "error" | "skipped"
    tcp_ms: int | None = None
    detail: str = ""  # may contain sensitive details: only goes to Telegram
    ips: list[str] = field(default_factory=list)  # resolved addresses: only go to the report API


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
    kind: str = ""  # failure category of the last attempt, see FAILURE_KINDS
    history: list[str] | None = None  # kind of every failed attempt, oldest first
    confirmed: bool = False  # failure was re-checked after confirm_delay
    probe: Probe | None = None
    cause: str = ""  # human readable verdict (Korean), set by diagnose()
    evidence: list[str] | None = None  # facts behind the verdict
    fail_stage: str = ""  # "DNS" | "TCP" | "TLS" | "TTFB" | "TRANSFER" | "HTTP" | "BODY" | "SLOW" | ""
    timings: StageTimings | None = None


# Failure categories and how they read in an alert.
FAILURE_KINDS = {
    "dns": "DNS 조회 실패",
    "refused": "연결 거부",
    "unreachable": "호스트 도달 불가",
    "connect_timeout": "연결 타임아웃",
    "read_timeout": "응답 대기 타임아웃",
    "reset": "연결 끊김",
    "ssl": "TLS 오류",
    "http": "HTTP 오류 응답",
    "content": "응답 내용 불일치",
    "slow": "응답 지연",
    "rate_limited": "요청 제한(429)",
    "other": "기타 오류",
}

_UNREACHABLE_ERRNOS = {getattr(errno, n) for n in ("EHOSTUNREACH", "ENETUNREACH", "EHOSTDOWN") if hasattr(errno, n)}


def classify_exception(exc: BaseException | str | None, connect_phase: bool) -> str:
    """Map a socket/urllib error to one of FAILURE_KINDS."""
    if isinstance(exc, socket.gaierror):
        return "dns"
    if isinstance(exc, ConnectionRefusedError):
        return "refused"
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "connect_timeout" if connect_phase else "read_timeout"
    if isinstance(exc, (ssl.SSLError, ssl.CertificateError)):
        return "ssl"
    if isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError)):
        return "reset"
    if isinstance(exc, OSError) and exc.errno in _UNREACHABLE_ERRNOS:
        return "unreachable"
    if isinstance(exc, str) and "timed out" in exc.lower():
        return "connect_timeout" if connect_phase else "read_timeout"
    return "other"


def _status_ok(status: int, ranges: list[tuple[int, int]]) -> bool:
    return any(lo <= status <= hi for lo, hi in ranges)


def _ip_subnet(ip_str: str) -> str | None:
    """Return the /24 (IPv4) or /64 (IPv6) network CIDR for an IP address."""
    try:
        addr = ipaddress.ip_address(ip_str)
    except ValueError:
        return None
    prefix = 24 if addr.version == 4 else 64
    return str(ipaddress.ip_network(f"{addr}/{prefix}", strict=False))


def _redact_ip_and_subnet(ip_str: str) -> None:
    REDACT.add(ip_str)
    subnet = _ip_subnet(ip_str)
    if subnet:
        REDACT.add(subnet)


def _infer_stage_from_kind(kind: str) -> str:
    return {
        "dns": "DNS",
        "refused": "TCP",
        "unreachable": "TCP",
        "connect_timeout": "TCP",
        "ssl": "TLS",
        "read_timeout": "TTFB",
        "reset": "TTFB",
        "http": "HTTP",
        "rate_limited": "HTTP",
        "content": "BODY",
        "slow": "SLOW",
    }.get(kind, "")


def _connect_tcp_timed(conn: http.client.HTTPConnection, timings: StageTimings, is_https: bool) -> None:
    timings.is_https = is_https
    timings.dns_ms = None
    timings.tcp_ms = None
    timings.tls_ms = None
    timings.ttfb_ms = None
    timings.transfer_ms = None
    timings.tls_proto = None
    timings.resolved_ips = []
    timings.failed_at = "DNS"

    dns_start = time.monotonic()
    infos = socket.getaddrinfo(conn.host, conn.port, 0, socket.SOCK_STREAM)
    timings.dns_ms = _ms(dns_start)
    ips: list[str] = []
    for info in infos:
        ip_str = info[4][0]
        _redact_ip_and_subnet(ip_str)
        if ip_str not in ips:
            ips.append(ip_str)
    timings.resolved_ips = ips

    timings.failed_at = "TCP"
    tcp_start = time.monotonic()
    sock: socket.socket | None = None
    last_err: BaseException | None = None
    for af, socktype, proto, _, sa in infos:
        s: socket.socket | None = None
        try:
            s = socket.socket(af, socktype, proto)
            if conn.timeout is not socket._GLOBAL_DEFAULT_TIMEOUT:
                s.settimeout(conn.timeout)
            if conn.source_address:
                s.bind(conn.source_address)
            s.connect(sa)
            sock = s
            break
        except BaseException as exc:
            last_err = exc
            if s is not None:
                try:
                    s.close()
                except OSError:
                    pass
    if sock is None:
        if last_err is not None:
            raise last_err
        raise OSError("getaddrinfo returns an empty list")
    timings.tcp_ms = _ms(tcp_start)
    conn.sock = sock
    if conn._tunnel_host:
        conn._tunnel()


class _TimedConnectionMixin:
    _timings: StageTimings
    _ttfb_start: float | None

    def endheaders(self, *args: Any, **kwargs: Any) -> None:
        super().endheaders(*args, **kwargs)  # type: ignore[misc]
        self._ttfb_start = time.monotonic()

    def getresponse(self) -> http.client.HTTPResponse:
        self._timings.failed_at = "TTFB"
        resp = super().getresponse()  # type: ignore[misc]
        start = getattr(self, "_ttfb_start", None)
        if start is not None:
            self._timings.ttfb_ms = _ms(start)
        self._timings.failed_at = None
        return resp


class _TimedHTTPConnection(_TimedConnectionMixin, http.client.HTTPConnection):
    def __init__(self, host: str, *args: Any, timings: StageTimings, **kwargs: Any) -> None:
        super().__init__(host, *args, **kwargs)
        self._timings = timings
        self._ttfb_start = None

    def connect(self) -> None:
        _connect_tcp_timed(self, self._timings, is_https=False)
        self._timings.failed_at = "TTFB"


class _TimedHTTPSConnection(_TimedConnectionMixin, http.client.HTTPSConnection):
    def __init__(self, host: str, *args: Any, timings: StageTimings, **kwargs: Any) -> None:
        super().__init__(host, *args, **kwargs)
        self._timings = timings
        self._ttfb_start = None

    def connect(self) -> None:
        _connect_tcp_timed(self, self._timings, is_https=True)
        self._timings.failed_at = "TLS"
        server_hostname = self._tunnel_host or self.host
        tls_start = time.monotonic()
        try:
            self.sock = self._context.wrap_socket(self.sock, server_hostname=server_hostname)
        except BaseException:
            if self.sock is not None:
                try:
                    self.sock.close()
                except OSError:
                    pass
                self.sock = None
            raise
        self._timings.tls_ms = _ms(tls_start)
        self._timings.tls_proto = self.sock.version()
        self._timings.failed_at = "TTFB"


class _TimedHTTPHandler(urllib.request.HTTPHandler):
    def __init__(self, timings: StageTimings, debuglevel: int = 0) -> None:
        super().__init__(debuglevel=debuglevel)
        self._timings = timings

    def http_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(
            lambda host, **kwargs: _TimedHTTPConnection(host, timings=self._timings, **kwargs),
            req,
        )


class _TimedHTTPSHandler(urllib.request.HTTPSHandler):
    def __init__(self, timings: StageTimings, context: ssl.SSLContext | None = None, debuglevel: int = 0) -> None:
        super().__init__(debuglevel=debuglevel, context=context)
        self._timings = timings

    def https_open(self, req: urllib.request.Request) -> http.client.HTTPResponse:
        return self.do_open(
            lambda host, **kwargs: _TimedHTTPSConnection(host, timings=self._timings, **kwargs),
            req,
            context=self._context,
        )


def check_once(t: Target, user_agent: str) -> Result:
    headers = {"User-Agent": user_agent, **t.headers}
    req = urllib.request.Request(t.full_url(), data=t.body, headers=headers, method=t.method)
    timings = StageTimings(is_https=t.url.lower().startswith("https://"))

    ctx = ssl.create_default_context()
    if not t.verify_ssl:
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
    handlers: list[urllib.request.BaseHandler] = [
        _TimedHTTPHandler(timings),
        _TimedHTTPSHandler(timings, context=ctx),
    ]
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
                timings.failed_at = "TRANSFER"
                tr_start = time.monotonic()
                body = resp.read(2 * 1024 * 1024)
                timings.transfer_ms = _ms(tr_start)
                timings.failed_at = None
    except urllib.error.HTTPError as exc:  # non-2xx: still a valid HTTP response
        status = exc.code
        timings.failed_at = None
        if status == 429:
            retry_after = _parse_retry_after(exc.headers.get("Retry-After") if exc.headers else None)
        if t.expected_body_contains is not None:
            try:
                body = exc.read(2 * 1024 * 1024)
            except Exception:
                body = b""
    except urllib.error.URLError as exc:
        # urllib wraps errors raised while connecting (DNS, TCP, TLS handshake,
        # sending the request) in URLError; errors while waiting for the
        # response are raised as they are. That tells the two phases apart.
        reason = exc.reason
        kind = classify_exception(reason, connect_phase=True)
        fail_stage = timings.failed_at or _infer_stage_from_kind(kind)
        if kind == "connect_timeout":
            return Result(t, False, None, _ms(start), f"connect timeout after {t.timeout:g}s",
                          kind=kind, fail_stage=fail_stage, timings=timings)
        return Result(t, False, None, _ms(start), f"connection error: {reason}",
                      kind=kind, fail_stage=fail_stage, timings=timings)
    except TimeoutError:
        fail_stage = timings.failed_at or "TTFB"
        return Result(t, False, status, _ms(start), f"timeout after {t.timeout:g}s",
                      kind="read_timeout", fail_stage=fail_stage, timings=timings)
    except (ssl.SSLError, OSError) as exc:
        kind = classify_exception(exc, connect_phase=False)
        fail_stage = timings.failed_at or _infer_stage_from_kind(kind)
        return Result(t, False, status, _ms(start), f"{type(exc).__name__}: {exc}",
                      kind=kind, fail_stage=fail_stage, timings=timings)
    except Exception as exc:  # defensive: never crash the whole run
        kind = "reset" if "RemoteDisconnected" in type(exc).__name__ or "BadStatusLine" in type(exc).__name__ else "other"
        fail_stage = timings.failed_at or _infer_stage_from_kind(kind)
        return Result(t, False, status, _ms(start), f"{type(exc).__name__}: {exc}",
                      kind=kind, fail_stage=fail_stage, timings=timings)

    elapsed = _ms(start)
    if status == 429 and not _status_ok(status, t.expected_status):
        # The server is alive but throttling us. Whether that counts as up is
        # decided in check() after retries.
        return Result(t, False, status, elapsed, "rate limited (HTTP 429)",
                      rate_limited=True, retry_after=retry_after, kind="rate_limited",
                      fail_stage="HTTP", timings=timings)
    if not _status_ok(status, t.expected_status):
        return Result(t, False, status, elapsed, f"unexpected status {status}",
                      kind="http", fail_stage="HTTP", timings=timings)
    if t.expected_body_contains is not None:
        text = body.decode("utf-8", errors="replace")
        if t.expected_body_contains not in text:
            return Result(t, False, status, elapsed, "expected text not found in response body",
                          kind="content", fail_stage="BODY", timings=timings)
    if t.max_response_ms is not None and elapsed > t.max_response_ms:
        return Result(t, False, status, elapsed, f"slow response: {elapsed}ms > {t.max_response_ms}ms",
                      kind="slow", fail_stage="SLOW", timings=timings)
    return Result(t, True, status, elapsed, timings=timings)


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
    history: list[str] = []
    for attempt in range(1, t.retries + 2):
        result = check_once(t, user_agent)
        result.attempts = attempt
        if result.ok:
            result.history = history
            return result
        history.append(result.kind or "other")
        if attempt <= t.retries:
            delay = t.retry_delay
            if result.rate_limited and result.retry_after is not None:
                delay = max(delay, min(result.retry_after, MAX_RETRY_AFTER))
            time.sleep(delay)
    result.history = history
    if result.rate_limited and t.treat_429_as == "up":
        # Still 429 after retries: the service answered, it is just throttling.
        result.ok = True
        result.fail_stage = ""
    return result


def recheck(r: Result, user_agent: str) -> Result:
    """One more attempt after confirm_delay, before a failure is announced.

    Restarts and reboots often take longer than the few seconds between the
    normal retries, so this waits longer and then tries exactly once more.
    """
    time.sleep(r.target.confirm_delay)
    again = check_once(r.target, user_agent)
    again.attempts = r.attempts + 1
    again.confirmed = True
    history = list(r.history or [])
    if not again.ok:
        history.append(again.kind or "other")
    again.history = history
    if again.rate_limited and r.target.treat_429_as == "up":
        again.ok = True
        again.fail_stage = ""
    return again


def check_recovery(t: Target, user_agent: str) -> Result:
    """Single probe used during recovery watch so down targets don't stall the loop."""
    r = check_once(t, user_agent)
    r.attempts = 1
    if r.rate_limited and t.treat_429_as == "up":
        r.ok = True
        r.fail_stage = ""
    return r


def needs_confirmation(r: Result, state: dict[str, Any]) -> bool:
    """True if this failure would send a new "down" alert in this run."""
    if r.ok or r.target.confirm_delay <= 0:
        return False
    s = state.get("targets", {}).get(r.target.key) or {}
    if s.get("status") == "down":
        return False  # already announced; reminders don't need a second look
    return int(s.get("fail_count", 0)) + 1 >= r.target.alert_after


# --------------------------------------------------------------------------
# Failure diagnosis
# --------------------------------------------------------------------------

PROBE_TIMEOUT = 5.0


def probe_host(t: Target, timeout: float = PROBE_TIMEOUT) -> Probe:
    """Resolve the host and open a bare TCP connection to its port.

    This separates "the machine/port is not there" from "the machine is there
    but the web application does not answer".
    """
    parts = urllib.parse.urlsplit(t.url)
    host = parts.hostname or ""
    try:
        port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
    except ValueError:
        port = 443 if parts.scheme.lower() == "https" else 80
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        return Probe(port, "fail", "skipped", detail=str(exc))
    except Exception as exc:  # pragma: no cover - defensive
        return Probe(port, "fail", "skipped", detail=f"{type(exc).__name__}: {exc}")
    ips: list[str] = []
    for info in infos:
        _redact_ip_and_subnet(info[4][0])  # resolved IPs/subnets are as sensitive as the hostname
        if info[4][0] not in ips:
            ips.append(info[4][0])

    last: Probe | None = None
    for family, socktype, proto, _, addr in infos[:4]:
        start = time.monotonic()
        sock = socket.socket(family, socktype, proto)
        sock.settimeout(timeout)
        try:
            sock.connect(addr)
            return Probe(port, "ok", "open", _ms(start), ips=ips)
        except Exception as exc:
            kind = classify_exception(exc, connect_phase=True)
            tcp = {"refused": "refused", "connect_timeout": "timeout", "unreachable": "unreachable"}.get(kind, "error")
            last = Probe(port, "ok", tcp, _ms(start), f"{type(exc).__name__}: {exc}", ips=ips)
            if tcp == "refused":
                return last  # a definite answer from the host
        finally:
            sock.close()
    return last or Probe(port, "ok", "error", detail="no address", ips=ips)


_GATEWAY_STATUS = {
    502: ("⚙️ 애플리케이션 다운 추정", "프록시(웹서버)는 응답하지만 뒤쪽 애플리케이션에 연결하지 못함(502)"),
    503: ("⚙️ 서비스 일시 중단", "서버는 켜져 있으나 서비스가 기동 중이거나 과부하/점검 중(503)"),
    504: ("🐢 애플리케이션 응답 지연", "프록시(웹서버)는 응답하지만 뒤쪽 애플리케이션이 제때 응답하지 않음(504)"),
    520: ("⚙️ 원본 서버 비정상 응답", "Cloudflare가 원본 서버에서 알 수 없는 응답을 받음(520)"),
    521: ("🔌 원본 서버 꺼짐 추정", "Cloudflare가 원본 서버 연결을 거부당함(521)"),
    522: ("🔌 원본 서버 응답 없음", "Cloudflare가 원본 서버에 연결하지 못함, 타임아웃(522)"),
    523: ("🔌 원본 서버 도달 불가", "Cloudflare가 원본 서버까지 도달하지 못함(523)"),
    524: ("🐢 원본 서버 응답 지연", "원본 서버에 연결은 됐지만 응답이 너무 늦음(524)"),
    525: ("🔒 원본 TLS 오류", "Cloudflare와 원본 서버 사이 TLS 협상 실패(525)"),
    526: ("🔒 원본 인증서 오류", "원본 서버 인증서가 유효하지 않음(526)"),
}

_TIMEOUT_KINDS = {"connect_timeout", "read_timeout"}
_NO_ANSWER_KINDS = {"connect_timeout", "unreachable"}


def _history_text(history: list[str]) -> str:
    counts: dict[str, int] = {}
    for k in history:
        counts[k] = counts.get(k, 0) + 1
    return ", ".join(f"{FAILURE_KINDS.get(k, k)} ×{n}" if n > 1 else FAILURE_KINDS.get(k, k)
                     for k, n in counts.items())


def diagnose(r: Result, probe: Probe | None = None) -> tuple[str, list[str]]:
    """Explain a failed result: (verdict, evidence). Never raises."""
    t = r.target
    kind = r.kind or "other"
    history = r.history or [kind]
    evidence: list[str] = []
    verdict = "❓ 원인 불명"

    if r.status is not None:
        if r.fail_stage == "TRANSFER":
            verdict = "⚙️ 응답 본문 전송 중단"
            evidence.append(f"HTTP {r.status} 헤더 수신 후 본문 전송 중 실패 ({r.error})")
        elif r.status in _GATEWAY_STATUS:
            verdict, why = _GATEWAY_STATUS[r.status]
            evidence.append(why)
        elif kind == "content":
            verdict = "⚙️ 서버는 응답, 내용 이상"
            evidence.append(f"HTTP {r.status} 응답이지만 기대한 문구가 없음")
        elif kind == "slow":
            verdict = "🐢 응답 지연"
            evidence.append(f"응답은 왔지만 {r.elapsed_ms}ms로 기준({t.max_response_ms}ms) 초과")
        elif r.status >= 500:
            verdict = "⚙️ 서버 내부 오류"
            evidence.append(f"서버는 켜져 있고 응답했지만 HTTP {r.status} (애플리케이션 오류)")
        elif r.status == 429:
            verdict = "⚙️ 요청 제한"
            evidence.append("서버가 요청을 제한하고 있음(429)")
        else:
            verdict = "⚙️ 예상과 다른 응답"
            evidence.append(f"서버는 켜져 있고 응답했지만 HTTP {r.status}")
        if r.elapsed_ms is not None:
            evidence.append(f"응답 시간 {r.elapsed_ms}ms")
    else:
        label = FAILURE_KINDS.get(kind, kind)
        if r.fail_stage == "TLS" and kind == "connect_timeout":
            evidence.append(f"HTTP 요청: TLS 협상 중 {t.timeout:g}초 타임아웃")
        elif kind in _TIMEOUT_KINDS:
            phase = "연결 단계" if kind == "connect_timeout" else "연결 후 응답 대기 중"
            evidence.append(f"HTTP 요청: {phase} {t.timeout:g}초 타임아웃")
        elif kind != "other":
            evidence.append(f"HTTP 요청: {label}")
        if probe is not None:
            if probe.dns == "fail":
                evidence.append("DNS 조회 실패")
            elif probe.tcp == "open":
                evidence.append(f"TCP {probe.port} 포트 직접 연결: 성공({probe.tcp_ms}ms)")
            elif probe.tcp == "refused":
                evidence.append(f"TCP {probe.port} 포트 직접 연결: 거부됨")
            elif probe.tcp == "timeout":
                evidence.append(f"TCP {probe.port} 포트 직접 연결: {PROBE_TIMEOUT:g}초간 응답 없음")
            elif probe.tcp == "unreachable":
                evidence.append(f"TCP {probe.port} 포트 직접 연결: 호스트 도달 불가")
            elif probe.tcp == "error":
                evidence.append(f"TCP {probe.port} 포트 직접 연결: 오류")
        tcp = probe.tcp if probe else ""

        if kind == "dns" or (probe and probe.dns == "fail"):
            verdict = "🌐 DNS 문제"
        elif r.fail_stage == "TLS" and kind == "connect_timeout":
            verdict = "🔒 TLS 핸드셰이크 지연/실패"
            if r.timings and r.timings.tcp_ms is not None:
                evidence.append(f"TCP 연결 성공({r.timings.tcp_ms}ms) 후 TLS 협상 중 타임아웃")
        elif r.fail_stage == "TRANSFER":
            verdict = "⚙️ 응답 본문 전송 중단"
            evidence.append("응답 헤더 수신 후 본문 전송 중 실패")
        elif kind == "ssl":
            verdict = "🔒 TLS/인증서 오류"
        elif tcp == "refused" or (not tcp and kind == "refused"):
            verdict = "⚙️ 서버는 켜져 있음, 서비스 꺼짐"
        elif tcp in ("timeout", "unreachable") or (not tcp and kind in _NO_ANSWER_KINDS):
            verdict = "🔌 서버 꺼짐 또는 네트워크 단절 추정"
        elif tcp == "open" and kind == "read_timeout":
            verdict = "🐢 응답 지연 (서버는 켜져 있음)"
        elif tcp == "open" and kind == "connect_timeout":
            verdict = "🐢 연결 지연 (서버는 켜져 있음)"
        elif tcp == "open" and kind == "refused":
            verdict = "⚙️ 서비스 재시작 중 추정"
        elif kind == "reset":
            verdict = "⚙️ 연결 끊김 (서비스 재시작/과부하 추정)"
        elif not tcp and kind == "read_timeout":
            verdict = "🐢 응답 지연"
        if r.elapsed_ms is not None and kind not in _TIMEOUT_KINDS | {"refused", "dns"}:
            evidence.append(f"실패까지 {r.elapsed_ms}ms")

    if r.timings is not None:
        stage_parts = []
        for s_name, s_val in (
            ("DNS", r.timings.dns_ms),
            ("TCP", r.timings.tcp_ms),
            ("TLS", r.timings.tls_ms),
            ("TTFB", r.timings.ttfb_ms),
            ("전송", r.timings.transfer_ms),
        ):
            if s_val is not None:
                stage_parts.append(f"{s_name} {s_val}ms")
        if stage_parts:
            evidence.append("구간: " + " → ".join(stage_parts))

    # The pattern over the attempts often says more than the last one.
    if len(history) > 1:
        evidence.append(f"시도 {len(history)}회: {_history_text(history)}")
        no_answer = any(k in _NO_ANSWER_KINDS for k in history)
        if no_answer and history[-1] == "refused":
            evidence.append("응답 없음 → 연결 거부로 바뀜: 서버 재부팅 직후 서비스가 아직 안 뜬 상태일 수 있음")
        elif history[0] == "refused" and history[-1] in _NO_ANSWER_KINDS:
            evidence.append("연결 거부 → 응답 없음으로 바뀜: 서버가 종료/재부팅 중일 수 있음")
        elif any(k in _TIMEOUT_KINDS for k in history) and any(k not in _TIMEOUT_KINDS for k in history):
            evidence.append("실패 유형이 시도마다 달라 불안정한 상태")
    if r.confirmed and r.target.confirm_delay > 0:
        evidence.append(f"{r.target.confirm_delay:g}초 후 재확인에서도 실패")
    return verdict, evidence


def explain_failures(results: list[Result], workers: int = 8) -> None:
    """Fill cause/evidence on failed results, probing hosts when there was no HTTP answer."""
    failed = [r for r in results if not r.ok]
    if not failed:
        return

    def work(r: Result) -> None:
        try:
            if r.status is None and r.kind != "dns":
                r.probe = probe_host(r.target)
            r.cause, r.evidence = diagnose(r, r.probe)
        except Exception as exc:  # defensive: an explanation must never break alerting
            r.cause, r.evidence = "❓ 원인 분석 실패", [type(exc).__name__]

    with ThreadPoolExecutor(max_workers=max(1, min(workers, len(failed)))) as pool:
        list(pool.map(work, failed))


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


def _target_html(t: Target) -> str:
    """Target as a tappable link showing the address without https://.

    The full URL goes only to the private Telegram chat, never to the Actions log.
    """
    if not t.show_url:
        return html.escape(t.name)
    url = t.full_url()
    shown = re.sub(r"^https?://", "", url)
    if shown.endswith("/") and shown.count("/") == 1:
        shown = shown[:-1]  # bare host: drop the lone trailing slash
    return f'<a href="{html.escape(url)}">{html.escape(shown)}</a>'


def _failure_detail(r: Result) -> str:
    """What went wrong, for the indented line under a failed target.

    The HTTP code is already on the row, so this says the diagnosed cause and,
    when there was no response, what kind of failure was seen, e.g.
    "🔌 서버 꺼짐 또는 네트워크 단절 추정 · 연결 타임아웃". The full evidence
    list stays in the report API (cause_evidence).
    """
    parts = [r.cause] if r.cause else []
    if r.status is not None:
        if r.cause:
            if r.kind in ("content", "slow"):
                parts.append(FAILURE_KINDS[r.kind])
        elif r.error and not r.error.startswith("unexpected status") and not r.rate_limited:
            parts.append(r.error)  # e.g. body check or slow response
    elif r.cause and r.kind and r.kind != "other":
        parts.append(FAILURE_KINDS.get(r.kind, r.kind))
    else:
        parts.append(r.error or "unknown")
    return html.escape(" · ".join(parts))


def _secs(ms: int) -> str:
    """Response time in seconds, short: 182 -> "0.2s", 1000 -> "1s", 12400 -> "12s"."""
    if ms >= 9950:
        return f"{round(ms / 1000)}s"
    return f"{max(ms, 100) / 1000:.1f}".removesuffix(".0") + "s"


def _fmt_stage_ms(ms: int) -> str:
    if ms < 1000:
        return f"{ms}ms"
    return f"{ms / 1000:.1f}".removesuffix(".0") + "s"


def _effective_fail_stage(r: Result) -> str:
    if r.ok:
        return ""
    if r.fail_stage:
        return r.fail_stage
    inferred = _infer_stage_from_kind(r.kind)
    if inferred:
        return inferred
    if r.status is not None:
        return "HTTP"
    return ""


def _format_stage_flow(r: Result, include_ms: bool = True) -> str:
    """Render stage-by-stage check progress up to the failing stage."""
    stage = _effective_fail_stage(r)
    if not stage:
        return ""
    is_https = r.timings.is_https if r.timings is not None else r.target.url.lower().startswith("https://")
    base_stages = ["DNS", "TCP", "TLS", "TTFB"] if is_https else ["DNS", "TCP", "TTFB"]
    stage_ms: dict[str, int | None] = {}
    if include_ms and r.timings is not None:
        stage_ms = {
            "DNS": r.timings.dns_ms,
            "TCP": r.timings.tcp_ms,
            "TLS": r.timings.tls_ms,
            "TTFB": r.timings.ttfb_ms,
        }

    parts: list[str] = []
    for s in base_stages:
        if s == stage:
            if r.kind in _TIMEOUT_KINDS:
                tag = f"({r.target.timeout:g}s 타임아웃)"
            elif r.kind and r.kind != "other":
                tag = f"({FAILURE_KINDS.get(r.kind, r.kind)})"
            else:
                tag = ""
            parts.append(f"{s} ❌ {tag}".strip())
            return " → ".join(parts)
        ms = stage_ms.get(s)
        parts.append(f"{s} {_fmt_stage_ms(ms)} ✅" if ms is not None else f"{s} ✅")

    if stage == "TRANSFER":
        parts.append("전송 ❌")
    elif stage == "HTTP":
        parts.append(f"HTTP ❌ ({r.status})" if r.status is not None else "HTTP ❌")
    elif stage == "BODY":
        parts.append("본문 ❌")
    elif stage == "SLOW":
        if r.target.max_response_ms is not None:
            parts.append(f"응답지연 ⚠️ ({_fmt_stage_ms(r.target.max_response_ms)} 초과)")
        else:
            parts.append("응답지연 ⚠️")
    else:
        parts.append(f"{stage} ❌")
    return " → ".join(parts)


_MULTI_SUFFIXES = {
    "go.kr", "re.kr", "co.kr", "or.kr", "ne.kr", "ac.kr", "pe.kr", "kg.kr",
    "co.jp", "ne.jp", "or.jp", "ac.jp",
    "co.uk", "org.uk", "ac.uk",
    "com.au", "net.au", "org.au",
}


def _primary_ip(r: Result) -> str | None:
    ips: list[str] = []
    if r.timings and r.timings.resolved_ips:
        ips = r.timings.resolved_ips
    elif r.probe and r.probe.ips:
        ips = r.probe.ips
    if not ips:
        return None
    for ip in ips:
        try:
            if ipaddress.ip_address(ip).version == 4:
                return ip
        except ValueError:
            pass
    return ips[0]


def _root_domain(host: str) -> str:
    host = host.strip().lower().rstrip(".")
    if not host:
        return ""
    try:
        ipaddress.ip_address(host)
        return host
    except ValueError:
        pass
    labels = [p for p in host.split(".") if p]
    if len(labels) >= 3 and f"{labels[-2]}.{labels[-1]}" in _MULTI_SUFFIXES:
        return ".".join(labels[-3:])
    if len(labels) >= 2:
        return ".".join(labels[-2:])
    return host


@dataclass
class _GroupBucket:
    key: tuple[str, str]
    icon: str
    label: str
    scope: str
    total_count: int
    down_count: int
    events: list[Event] = field(default_factory=list)

    @property
    def up_count(self) -> int:
        return max(0, self.total_count - self.down_count)


def _assign_groups(events: list[Event], all_results: list[Result]) -> list[_GroupBucket]:
    """Group events automatically by resolved server IP, /24 subnet, or root domain."""
    pool: dict[str, Result] = {}
    for r in all_results:
        pool[r.target.key] = r
    for e in events:
        pool[e.result.target.key] = e.result

    subnet_ips: dict[str, set[str]] = {}
    ip_counts: dict[str, int] = {}
    event_subnet_ips: dict[str, set[str]] = {}
    meta: dict[str, tuple[str | None, str | None, str]] = {}

    for key, r in pool.items():
        if not r.target.show_url:
            continue
        ip = _primary_ip(r)
        subnet = _ip_subnet(ip) if ip else None
        host = (urllib.parse.urlsplit(r.target.url).hostname or "").lower()
        domain = _root_domain(host) or r.target.name
        meta[key] = (ip, subnet, domain)
        if ip:
            ip_counts[ip] = ip_counts.get(ip, 0) + 1
            if subnet:
                subnet_ips.setdefault(subnet, set()).add(ip)

    for e in events:
        if not e.result.target.show_url:
            continue
        ip = _primary_ip(e.result)
        subnet = _ip_subnet(ip) if ip else None
        if ip and subnet:
            event_subnet_ips.setdefault(subnet, set()).add(ip)

    def spec_for(r: Result) -> tuple[tuple[str, str], str, str, str]:
        if not r.target.show_url:
            return (("hidden", r.target.key), "", "", "")
        ip, subnet, domain = meta[r.target.key]
        if ip:
            if subnet and len(subnet_ips.get(subnet, ())) >= 2 and (
                len(event_subnet_ips.get(subnet, ())) >= 2 or ip_counts.get(ip, 0) == 1
            ):
                return (("subnet", subnet), "🌐", subnet, "동일 대역")
            return (("ip", ip), "🖥️", ip, "동일 서버")
        return (("domain", domain), "🌐", domain, "동일 도메인")

    group_totals: dict[tuple[str, str], int] = {}
    group_downs: dict[tuple[str, str], int] = {}
    for r in pool.values():
        gkey = spec_for(r)[0]
        group_totals[gkey] = group_totals.get(gkey, 0) + 1
        if not r.ok:
            group_downs[gkey] = group_downs.get(gkey, 0) + 1

    buckets: dict[tuple[str, str], _GroupBucket] = {}
    ordered: list[_GroupBucket] = []
    for e in events:
        gkey, icon, label, scope = spec_for(e.result)
        bucket = buckets.get(gkey)
        if bucket is None:
            bucket = _GroupBucket(
                key=gkey,
                icon=icon,
                label=label,
                scope=scope,
                total_count=group_totals.get(gkey, 1),
                down_count=group_downs.get(gkey, 0),
            )
            buckets[gkey] = bucket
            ordered.append(bucket)
        bucket.events.append(e)
    return ordered


def _row(r: Result, extra: str = "", detail: str = "", ms_width: int = 0) -> str:
    """One target: icon, monospace code (and response time), link, optional detail.

    Only ASCII goes inside <code>, so the columns line up on every client.
    A failed target is bold and its detail goes on an indented second line.
    """
    code = f"{r.status:>3}" if r.status is not None else "  -"
    if ms_width:
        ms = _secs(r.elapsed_ms) if r.ok else "-"
        code += f" {ms:>{ms_width}}"
    text = f"{'✅' if r.ok else '💀'} <code>{code}</code> {_target_html(r.target)}{extra}"
    if detail:
        text += f"\n   {detail}"
    return text if r.ok else f"<b>{text}</b>"


def _group_header_line(bucket: _GroupBucket) -> str:
    if bucket.up_count == 0:
        summary = f"{bucket.down_count}/{bucket.total_count} 전체 장애 ({bucket.scope})"
    else:
        summary = f"{bucket.down_count}/{bucket.total_count} 일부 장애 ({bucket.up_count}건 정상)"
    return f"{bucket.icon} <b>{html.escape(bucket.label)}</b> · {summary}"


def _target_card(e: Event, now: float, include_divider: bool = True) -> str:
    r = e.result
    t = r.target
    lines: list[str] = []
    if include_divider:
        lines.append("━━━━━━━━━━━━━━━━━━")
    lines.append(f"🔴 <b>{_target_html(t)}</b>")
    status_str = f"HTTP {r.status}" if r.status is not None else "응답 없음"
    status_parts = [f"<code>{status_str}</code>"]
    if r.attempts > 1:
        att = f"시도 {r.attempts}회"
        if r.confirmed:
            att += " (재확인 포함)"
        status_parts.append(att)
    if e.kind == "still_down" and e.down_since is not None:
        status_parts.append(f"지속 {fmt_duration(now - e.down_since)}")
    lines.append("• 상태: " + " · ".join(status_parts))
    flow = _format_stage_flow(r, include_ms=True)
    if flow:
        lines.append(f"• 구간: {html.escape(flow)}")
    detail = _failure_detail(r)
    if detail:
        lines.append(f"• 원인: {detail}")
    return "\n".join(lines)


def _chunk_tree_cards(header_lines: list[str], item_lines: list[str], max_card_len: int) -> list[str]:
    """Pack tree lines under header_lines, splitting cleanly across cards if needed."""
    def render(chunk: list[str]) -> str:
        tree = []
        last = len(chunk) - 1
        for i, line in enumerate(chunk):
            branch = "└" if i == last else "├"
            tree.append(f"  {branch} {line}")
        return "\n".join(header_lines + tree)

    cards: list[str] = []
    cur: list[str] = []
    for line in item_lines:
        candidate = cur + [line]
        if cur and len(render(candidate)) > max_card_len:
            cards.append(render(cur))
            cur = [line]
        else:
            cur = candidate
    if cur:
        cards.append(render(cur))
    return cards


def _down_group_cards(bucket: _GroupBucket, now: float, max_card_len: int) -> list[str]:
    evs = bucket.events
    if len(evs) == 1:
        if bucket.total_count > 1 and bucket.icon:
            card = "━━━━━━━━━━━━━━━━━━\n" + _group_header_line(bucket) + "\n" + _target_card(evs[0], now, include_divider=False)
            return [card]
        return [_target_card(evs[0], now, include_divider=True)]

    signatures = {(_effective_fail_stage(e.result), _failure_detail(e.result)) for e in evs}
    if len(signatures) == 1:
        sample = evs[0].result
        durations = [fmt_duration(now - e.down_since) if e.down_since is not None else "" for e in evs]
        same_dur = (evs[0].kind == "still_down" and len(set(durations)) == 1 and durations[0])
        header_lines = ["━━━━━━━━━━━━━━━━━━"]
        grp_line = _group_header_line(bucket)
        if same_dur:
            grp_line += f" · 지속 {durations[0]}"
        header_lines.append(grp_line)
        flow = _format_stage_flow(sample, include_ms=False)
        if flow:
            header_lines.append(f"• 구간: {html.escape(flow)}")
        detail = _failure_detail(sample)
        if detail:
            header_lines.append(f"• 원인: {detail}")
        header_lines.append("• 대상:")
        item_lines = []
        for e, dur in zip(evs, durations):
            r = e.result
            code = f"HTTP {r.status}" if r.status is not None else "-"
            line = f"{_target_html(r.target)}  (<code>{code}</code>)"
            if e.kind == "still_down" and dur and not same_dur:
                line += f" · 지속 {dur}"
            item_lines.append(line)
        return _chunk_tree_cards(header_lines, item_lines, max_card_len)

    cards = ["━━━━━━━━━━━━━━━━━━\n" + _group_header_line(bucket) + "\n" + _target_card(evs[0], now, include_divider=False)]
    for e in evs[1:]:
        cards.append(_target_card(e, now, include_divider=False))
    return cards


def _recovered_line(e: Event) -> str:
    r = e.result
    code = f"{r.status:>3}" if r.status is not None else "  -"
    if r.elapsed_ms is not None:
        code = f"{code} {_secs(r.elapsed_ms)}"
    extra = " · rate limited" if r.rate_limited else ""
    return f"✅ <code>{code}</code> {_target_html(r.target)}{extra}"


def _recovered_group_cards(bucket: _GroupBucket, max_card_len: int) -> list[str]:
    evs = bucket.events
    if len(evs) == 1:
        return ["━━━━━━━━━━━━━━━━━━\n" + _recovered_line(evs[0])]
    header_lines = [
        "━━━━━━━━━━━━━━━━━━",
        f"{bucket.icon} <b>{html.escape(bucket.label)}</b> · {len(evs)}건 복구",
    ]
    item_lines = [_recovered_line(e) for e in evs]
    return _chunk_tree_cards(header_lines, item_lines, max_card_len)


# Order in which kinds appear, with (single-kind title, time label, mixed-section title).
_KINDS = {
    "down": ("🚨 <b>서비스 장애 감지</b>", "🕒", "🚨 <b>장애 감지"),
    "still_down": ("⚠️ <b>서비스 장애 지속</b>", "🕒", "⚠️ <b>장애 지속"),
    "recovered": ("✅ <b>서비스 정상 복구</b>", "🕒", "✅ <b>정상 복구"),
}


def _pack(header: str, entries: list[tuple[str, str | None, str]], limit: int,
          item_sep: str = "\n") -> list[str]:
    """Join entries under a header, splitting into several messages if needed.

    entries are (group, group title or None, item text). A new group starts
    after a blank line (with its title, if any); items of the same group follow
    separated by `item_sep`. A continuation message repeats the header with
    "(계속)" and the group title.
    """
    def piece_for(title: str | None, text: str, new_group: bool) -> str:
        if new_group:
            return "\n\n" + (f"{title}\n" if title else "") + text
        return item_sep + text

    def with_cont(h: str) -> str:
        first, *rest = h.split("\n", 1)
        return f"{first} (계속)" + (f"\n{rest[0]}" if rest else "")

    messages: list[str] = []
    cur, cur_group, has_items = header, None, False
    for group, title, text in entries:
        piece = piece_for(title, text, not has_items or group != cur_group)
        if has_items and len(cur) + len(piece) > limit:
            messages.append(cur)
            cur, has_items = with_cont(header), False
            piece = piece_for(title, text, True)
        if len(cur) + len(piece) > limit:  # a single huge item: drop its markup and truncate
            plain = html.escape(html.unescape(re.sub(r"<[^>]+>", "", piece)), quote=False)
            piece = plain[: max(limit - len(cur) - 1, 0)].rsplit("&", 1)[0] + "…"
        cur += piece
        cur_group, has_items = group, True
    messages.append(cur)
    return messages


def build_messages(events: list[Event], now: float, run_url: str | None = None,
                   limit: int = TELEGRAM_MAX_LEN, all_results: list[Result] | None = None) -> list[str]:
    """One combined Telegram message per run (split only if it gets too long)."""
    if not events:
        return []
    pool = all_results if all_results is not None else [e.result for e in events]
    by_kind: dict[str, list[Event]] = {k: [] for k in _KINDS}
    for e in events:
        by_kind[e.kind].append(e)
    kinds = [k for k in _KINDS if by_kind[k]]

    if len(kinds) == 1:
        kind = kinds[0]
        group = by_kind[kind]
        title, time_icon, _ = _KINDS[kind]
        when = min((e.down_since or now) for e in group) if kind == "down" else now
        header = f"{title} ({len(group)}건)\n{time_icon} {fmt_time(when)}"
        max_card_len = max(limit - len(header) - 24, 100)
        entries: list[tuple[str, str | None, str]] = []
        for bucket in _assign_groups(group, pool):
            cards = (
                _recovered_group_cards(bucket, max_card_len)
                if kind == "recovered"
                else _down_group_cards(bucket, now, max_card_len)
            )
            entries.extend((kind, None, c) for c in cards)
        return _pack(header, entries, limit, item_sep="\n\n")

    header = f"📋 <b>서비스 체크 결과</b>\n🕒 {fmt_time(now)}"
    entries = []
    for kind in kinds:
        group = by_kind[kind]
        section = f"{_KINDS[kind][2]} ({len(group)}건)</b>"
        max_card_len = max(limit - len(header) - len(section) - 24, 100)
        for bucket in _assign_groups(group, pool):
            cards = (
                _recovered_group_cards(bucket, max_card_len)
                if kind == "recovered"
                else _down_group_cards(bucket, now, max_card_len)
            )
            entries.extend((kind, section, c) for c in cards)
    return _pack(header, entries, limit, item_sep="\n\n")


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


def _summary_detail(r: Result) -> str:
    detail = _failure_detail(r)
    stage = _effective_fail_stage(r)
    if stage:
        return f"[{html.escape(stage)}] {detail}" if detail else f"[{html.escape(stage)}]"
    return detail


def build_summary(results: list[Result], now: float, limit: int = TELEGRAM_MAX_LEN) -> list[str]:
    """Status of every target: failed ones first (bold), then the healthy ones."""
    total = len(results)
    up = sum(1 for r in results if r.ok)
    if up == total:
        title = f"✅ 서비스 체크 정상 ({up}/{total})"
    else:
        title = f"⚠️ 서비스 체크 상태: 비정상 {total - up}건 ({up}/{total} 정상)"
    header = f"{title}\n• 확인 시각: {fmt_time(now)}"
    ms_width = max([len(_secs(r.elapsed_ms)) for r in results if r.ok] or [1])
    entries = [("down", None, _row(r, detail=_summary_detail(r), ms_width=ms_width))
               for r in results if not r.ok]
    entries += [("up", None, _row(r, extra=" · rate limited" if r.rate_limited else "", ms_width=ms_width))
                for r in results if r.ok]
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

DEFAULT_REPORT_MODE = "all"
REPORT_MODES = ("error", "all")


def should_report(mode: str, results: list[Result]) -> bool:
    if mode == "error":
        return any(not r.ok for r in results)
    return True  # all: every run is recorded


AZURE_IMDS_LOCATION = ("http://169.254.169.254/metadata/instance/compute/location"
                       "?api-version=2021-02-01&format=text")


def runner_info() -> dict[str, Any]:
    """Where this run executed. Failures of some targets depend on the runner's region / egress IP.

    The region comes from RUNNER_REGION if set, otherwise (GitHub-hosted runners run on Azure)
    from the Azure instance metadata service, best effort with a short timeout. The public IP
    is not looked up here: the report API sees it as the caller's address.
    """
    info: dict[str, Any] = {
        "os": os.environ.get("RUNNER_OS") or None,
        "arch": os.environ.get("RUNNER_ARCH") or None,
        "name": os.environ.get("RUNNER_NAME") or None,
        "environment": os.environ.get("RUNNER_ENVIRONMENT") or None,
        "region": (os.environ.get("RUNNER_REGION") or "").strip() or None,
    }
    if info["region"] is None and IN_ACTIONS and info["environment"] in (None, "github-hosted"):
        info["region"] = azure_region()
    return info


def azure_region(timeout: float = 2) -> str | None:
    req = urllib.request.Request(AZURE_IMDS_LOCATION, headers={"Metadata": "true"})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))  # IMDS must not go through a proxy
    try:
        with opener.open(req, timeout=timeout) as resp:
            region = resp.read(64).decode("ascii", "replace").strip()
    except Exception:
        return None
    return region if re.fullmatch(r"[a-z0-9-]{2,40}", region) else None


def build_report(results: list[Result], events: list[Event], state: dict[str, Any],
                 now: float, run_url: str | None, runner: dict[str, Any] | None = None,
                 errors_only: bool = False) -> dict[str, Any]:
    event_by_key = {e.result.target.key: e.kind for e in events}
    included = [r for r in results if not r.ok] if errors_only else results
    items = []
    for r in included:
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
            "failure_kind": (r.kind or None) if not r.ok else None,
            "fail_stage": (_effective_fail_stage(r) or None) if not r.ok else None,
            "timings": _timings_report(r.timings),
            "cause": (r.cause or None) if not r.ok else None,
            "cause_evidence": (r.evidence or None) if not r.ok else None,
            "attempt_kinds": (list(r.history) or None) if not r.ok and r.history else None,
            "confirmed": r.confirmed if not r.ok else None,
            "probe": _probe_report(r.probe),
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
        "runner": runner or {},
        "summary": {"total": len(results), "up": len(results) - down, "down": down},
        "results": items,
    }


def _probe_report(p: Probe | None) -> dict[str, Any] | None:
    if p is None:
        return None
    return {"dns": p.dns, "tcp": p.tcp, "tcp_ms": p.tcp_ms, "port": p.port, "resolved_ips": p.ips or None}


def _timings_report(t: StageTimings | None) -> dict[str, Any] | None:
    if t is None:
        return None
    return {
        "dns_ms": t.dns_ms,
        "tcp_ms": t.tcp_ms,
        "tls_ms": t.tls_ms,
        "ttfb_ms": t.ttfb_ms,
        "transfer_ms": t.transfer_ms,
        "tls_proto": t.tls_proto,
        "resolved_ips": t.resolved_ips or None,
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


# Waits between report attempts (seconds). Long enough to ride out a short outage of the
# receiving side (e.g. its search store restarting for an upgrade takes ~2-3 minutes),
# so one run's results are not lost. Worst case: sum(delays) + attempts * timeout ≈ 4.5 minutes.
# Used only when every target is up: the report is then the last thing the run does
# (after alerts and state save), so the wait delays nothing.
REPORT_RETRY_DELAYS = (10, 30, 60, 90)
# When a target is down (the receiver may be down with it) or during the recovery watch,
# keep retries short so the watch budget and the job timeout are not eaten by the report.
REPORT_RETRY_DELAYS_QUICK = (2, 4)


def send_report(url: str, headers: dict[str, str], payload: dict[str, Any], timeout: float = 15,
                delays: tuple[float, ...] = REPORT_RETRY_DELAYS) -> None:
    data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    all_headers = {"Content-Type": "application/json", "User-Agent": "uptime-notifier/1.0", **headers}
    last_err = ""
    attempts = len(delays) + 1
    for attempt in range(attempts):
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
        if attempt < attempts - 1:
            time.sleep(delays[attempt])
    raise RuntimeError(f"report API failed after {attempts} attempts: {last_err}")


# --------------------------------------------------------------------------
# Adaptive recovery watch (poll down targets more frequently until recovered)
# --------------------------------------------------------------------------

DEFAULT_RECOVERY_WATCH_SECONDS = 0
DEFAULT_RECOVERY_WATCH_INTERVAL = 60
MIN_RECOVERY_WATCH_INTERVAL = 5


def parse_watch_seconds(raw: str | None) -> float:
    """'450' -> 450.0. Empty/None/0/'off'/'none' disables recovery watch (returns 0.0)."""
    if raw is None or not raw.strip():
        return float(DEFAULT_RECOVERY_WATCH_SECONDS)
    s = raw.strip().lower()
    if s in ("off", "none", "-"):
        return 0.0
    try:
        val = float(s)
    except ValueError:
        raise ConfigError(f"RECOVERY_WATCH_SECONDS is invalid: {raw!r} (use seconds >= 0, or off)") from None
    if val < 0:
        raise ConfigError(f"RECOVERY_WATCH_SECONDS must be >= 0: {raw!r}")
    return val


def parse_watch_interval(raw: str | None) -> float:
    """'60' -> 60.0. Empty/None uses default (60s)."""
    if raw is None or not raw.strip():
        return float(DEFAULT_RECOVERY_WATCH_INTERVAL)
    try:
        val = float(raw.strip())
    except ValueError:
        raise ConfigError(
            f"RECOVERY_WATCH_INTERVAL is invalid: {raw!r} (use seconds >= {MIN_RECOVERY_WATCH_INTERVAL})"
        ) from None
    if val < MIN_RECOVERY_WATCH_INTERVAL:
        raise ConfigError(f"RECOVERY_WATCH_INTERVAL must be >= {MIN_RECOVERY_WATCH_INTERVAL}: {raw!r}")
    return val


def _recovery_watch_config() -> tuple[float, float]:
    try:
        watch_seconds = parse_watch_seconds(os.environ.get("RECOVERY_WATCH_SECONDS"))
    except ConfigError as exc:
        warn(f"{exc}; recovery watch disabled")
        return 0.0, float(DEFAULT_RECOVERY_WATCH_INTERVAL)
    if watch_seconds <= 0:
        return 0.0, float(DEFAULT_RECOVERY_WATCH_INTERVAL)
    try:
        watch_interval = parse_watch_interval(os.environ.get("RECOVERY_WATCH_INTERVAL"))
    except ConfigError as exc:
        warn(f"{exc}; using {DEFAULT_RECOVERY_WATCH_INTERVAL}s")
        watch_interval = float(DEFAULT_RECOVERY_WATCH_INTERVAL)
    return watch_seconds, watch_interval


def main(argv: list[str] | None = None) -> int:
    run_start = time.monotonic()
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

    now = time.time()
    state = load_state(args.state)

    # Before announcing a new outage, wait a little and look once more.
    pending = [i for i, r in enumerate(results) if needs_confirmation(r, state)]
    if pending:
        log(f"Re-checking {len(pending)} failed target(s) before alerting...")
        with ThreadPoolExecutor(max_workers=max(1, min(args.workers, len(pending)))) as pool:
            for i, again in zip(pending, pool.map(lambda i: recheck(results[i], ua), pending)):
                results[i] = again
        now = time.time()

    explain_failures(results, args.workers)

    for r in results:
        if r.ok and r.rate_limited:
            log(f"  [UP]   {r.target.name}: HTTP 429 rate limited, counted as up (attempts: {r.attempts})")
        elif r.ok:
            note = ", passed on re-check" if r.confirmed else ""
            log(f"  [UP]   {r.target.name}: HTTP {r.status} in {r.elapsed_ms}ms (attempts: {r.attempts}{note})")
        else:
            # Error details may include hostnames; REDACT removes known values.
            stage = _effective_fail_stage(r)
            stage_tag = f"[{stage}] " if stage else ""
            log(f"  [DOWN] {r.target.name}: {stage_tag}{r.error} (attempts: {r.attempts}) -> {r.cause}")

    events = apply_results(state, results, now)
    messages = build_messages(events, now, run_url, all_results=results)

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
    report_mode = (os.environ.get("REPORT_MODE") or DEFAULT_REPORT_MODE).strip().lower()
    if report_url:
        REDACT.add_url(report_url)
        if report_mode not in REPORT_MODES:
            warn(f"unknown REPORT_MODE '{report_mode}', using {DEFAULT_REPORT_MODE}")
            report_mode = DEFAULT_REPORT_MODE

    cached_runner: dict[str, Any] | None = None

    def emit_report(rep_results: list[Result], rep_events: list[Event], rep_now: float,
                    quick: bool = True) -> None:
        nonlocal cached_runner
        if not report_url or not should_report(report_mode, rep_results):
            return
        if cached_runner is None:
            cached_runner = runner_info()
        payload = build_report(rep_results, rep_events, state, rep_now, run_url, cached_runner,
                               errors_only=(report_mode == "error"))
        if args.dry_run:
            print("----- report payload (dry-run) -----")
            print(json.dumps(payload, ensure_ascii=False, indent=2))
            return
        try:
            headers = parse_report_headers(os.environ.get("REPORT_HEADERS", ""))
            send_report(report_url, headers, payload,
                        delays=REPORT_RETRY_DELAYS_QUICK if quick else REPORT_RETRY_DELAYS)
            log(f"Report sent ({report_mode}).")
        except Exception as exc:
            # Telegram is the primary channel: a report failure only warns.
            warn(str(exc))

    # Alerts and state first, report last: with every target up the report may wait minutes on
    # retries (REPORT_RETRY_DELAYS) and must delay neither an alert nor the state save (a run
    # killed mid-wait must not re-send alerts next time). With a target down, retry quickly
    # so the recovery watch below keeps its budget. Sent even when alert delivery fails.
    any_down = any((state["targets"].get(t.key) or {}).get("status") == "down" for t in targets)
    sent_ok = deliver(messages)
    if not sent_ok:
        emit_report(results, events, now, quick=True)
        # Do not persist transitions we failed to announce: next run retries the alert.
        error("alerts could not be delivered; state not updated")
        write_summary(results, [])
        return 2

    if summary_slot:
        mark_summary_sent(state, summary_slot)
    save_state(args.state, state)
    emit_report(results, events, now, quick=any_down)

    all_events = list(events)
    watch_seconds, watch_interval = _recovery_watch_config()
    down_indices = [i for i, t in enumerate(targets)
                    if (state["targets"].get(t.key) or {}).get("status") == "down"]
    if watch_seconds > 0 and down_indices:
        deadline = run_start + watch_seconds
        max_rounds = max(1, int(watch_seconds // watch_interval))
        log(f"Watching {len(down_indices)} down target(s) for recovery every {watch_interval:g}s "
            f"(budget {watch_seconds:g}s)...")
        for round_num in range(1, max_rounds + 1):
            remaining = deadline - time.monotonic()
            if remaining < watch_interval * 0.5:
                break
            time.sleep(min(watch_interval, remaining))
            with ThreadPoolExecutor(max_workers=max(1, min(args.workers, len(down_indices)))) as pool:
                watched_results = list(pool.map(lambda idx: check_recovery(targets[idx], ua), down_indices))
            watch_now = time.time()
            recovered: list[tuple[int, Result]] = []
            still_down: list[int] = []
            for idx, r in zip(down_indices, watched_results):
                if r.ok:
                    recovered.append((idx, r))
                else:
                    still_down.append(idx)
            if recovered:
                prev_states = {
                    targets[idx].key: dict(state["targets"][targets[idx].key])
                    for idx, _ in recovered
                }
                rec_events: list[Event] = []
                rec_results: list[Result] = []
                for idx, r in recovered:
                    t = targets[idx]
                    s = state["targets"][t.key]
                    rec_events.append(Event("recovered", r, s.get("down_since")))
                    s.update(status="up", fail_count=0, last_check=int(watch_now))
                    s.pop("down_since", None)
                    s.pop("last_alert", None)
                    s.pop("first_fail", None)
                    rec_results.append(r)
                    if r.rate_limited:
                        log(f"  [RECOVERED] {t.name}: HTTP 429 rate limited, counted as up")
                    else:
                        log(f"  [RECOVERED] {t.name}: HTTP {r.status} in {r.elapsed_ms}ms")
                watch_results = list(results)
                for idx, r in recovered:
                    watch_results[idx] = r
                rec_messages = build_messages(rec_events, watch_now, run_url, all_results=watch_results)
                if deliver(rec_messages):
                    for idx, r in recovered:
                        results[idx] = r
                    all_events.extend(rec_events)
                    save_state(args.state, state)
                    emit_report(rec_results, rec_events, watch_now)
                    down_indices = still_down
                else:
                    for k, v in prev_states.items():
                        state["targets"][k] = v
                    warn("recovery alert could not be delivered; keeping target(s) in watch list")
            else:
                log(f"Watch round {round_num}: {len(down_indices)} target(s) still down.")
            if not down_indices:
                log("All watched targets recovered.")
                break

    write_summary(results, all_events)
    down = sum(1 for r in results if not r.ok)
    log(f"Done: {len(results) - down} up, {down} down, {len(all_events)} alert(s).")
    if args.fail_on_down and down:
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
