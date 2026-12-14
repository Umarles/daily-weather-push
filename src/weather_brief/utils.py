"""Shared HTTP, formatting, privacy redaction, and meteorological helpers."""

from __future__ import annotations

import contextlib
import gzip
import hashlib
import http.client
import json
import math
import re
import socket
import ssl
import sys
import time
import urllib.error
import urllib.request
import zlib
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

USER_AGENT = "daily-weather-push/2.2.0 (+https://github.com)"
HTTP_TIMEOUT = 15
RETRYABLE_HTTP_CODES = {429, 500, 502, 503, 504}
POST_RETRYABLE_HTTP_CODES = frozenset({502, 503, 504})


def is_truthy(val: str | None) -> bool:
    return (val or "").strip().lower() in ("1", "true", "yes", "on")


def sanitize_log_text(text: str, mask_logs: bool) -> str:
    if not mask_logs:
        return text
    cleaned = re.sub(r"https?://\S+", "<redacted-url>", text)
    cleaned = re.sub(r"-?\d+\.\d{2,}", "<redacted-num>", cleaned)
    return cleaned


def compute_location_hash(location_key: str, lat: float, lon: float) -> str:
    raw = f"{location_key}:{lat:.4f},{lon:.4f}".encode()
    return hashlib.sha256(raw).hexdigest()[:12]


def get_local_now(tz_name: str) -> datetime:
    try:
        return datetime.now(ZoneInfo(tz_name))
    except (ZoneInfoNotFoundError, KeyError, ValueError):
        return datetime.now(timezone(timedelta(hours=8)))


def _decompress_if_gzip(raw: bytes, encoding: str = "") -> bytes:
    if "gzip" in encoding.lower() or (len(raw) >= 2 and raw[:2] == b"\x1f\x8b"):
        try:
            return gzip.decompress(raw)
        except (OSError, EOFError, zlib.error):
            return raw
    return raw


def _extract_http_error_detail(exc: urllib.error.HTTPError) -> str:
    try:
        enc = (exc.headers.get("Content-Encoding") if exc.headers else "") or ""
        err_raw = _decompress_if_gzip(exc.read(), enc)
        err_json = json.loads(err_raw.decode(errors="replace"))
        if isinstance(err_json, dict):
            err_obj = err_json.get("error") if isinstance(err_json.get("error"), dict) else err_json
            title = str(err_obj.get("title") or "").strip()
            msg = str(err_obj.get("detail") or err_obj.get("message") or "").strip()
            parts = [p for p in (title, msg) if p]
            if parts:
                return f" ({': '.join(parts)})"
    except (OSError, http.client.HTTPException, ValueError, TypeError, AttributeError):
        pass
    return ""


def classify_network_error(exc: BaseException) -> str:
    """Classify an exception into a privacy-safe whitelisted reason code (no URLs, hosts, or raw messages)."""
    if isinstance(exc, urllib.error.HTTPError):
        return f"http_{exc.code}"
    if isinstance(exc, urllib.error.URLError):
        reason = exc.reason
        if isinstance(reason, BaseException):
            return classify_network_error(reason)
        reason_text = str(reason or "").lower()
        if "timed out" in reason_text or "timeout" in reason_text:
            return "timeout"
        if "ssl" in reason_text or "tls" in reason_text or "eof" in reason_text:
            return "ssl"
        if "name or service" in reason_text or "getaddrinfo" in reason_text or "nodename" in reason_text:
            return "dns"
        return "url_error"
    if isinstance(exc, TimeoutError):
        return "timeout"
    if isinstance(exc, ssl.SSLError):
        return "ssl"
    if isinstance(exc, socket.gaierror):
        return "dns"
    if isinstance(exc, (ConnectionResetError, ConnectionRefusedError, ConnectionAbortedError, BrokenPipeError)):
        return "conn"
    if isinstance(exc, RuntimeError):
        match = re.match(r"^HTTP (\d{3})\b", str(exc))
        if match:
            return f"http_{match.group(1)}"
    return "other"


def format_error_reason_suffix(exc: BaseException) -> str:
    reason = classify_network_error(exc)
    return f" reason={reason}" if reason != "other" else ""


def log_provider_warning(
    source: str,
    stage: str,
    exc: BaseException,
    *,
    mask_logs: bool,
    plain_prefix: str,
    fallback: str | None = None,
) -> None:
    if mask_logs:
        fb = f" fallback={fallback}" if fallback else ""
        print(
            f"[warn] source={source} stage={stage}{fb} error={type(exc).__name__}{format_error_reason_suffix(exc)}",
            file=sys.stderr,
        )
    else:
        print(f"[warn] {plain_prefix}: {exc}", file=sys.stderr)


def _parse_retry_after_seconds(exc: urllib.error.HTTPError, max_seconds: float = 30.0) -> float | None:
    if not exc.headers:
        return None
    raw = str(exc.headers.get("Retry-After") or "").strip()
    if raw.isdigit():
        return min(float(raw), max_seconds)
    return None


def _http_request_json(
    url: str,
    *,
    method: str,
    headers: dict[str, str],
    data: bytes | None = None,
    timeout: int = HTTP_TIMEOUT,
    retries: int = 3,
    backoff_base: float = 3.0,
    retryable_codes: set[int] | frozenset[int] = RETRYABLE_HTTP_CODES,
    decompress_gzip: bool = False,
    honor_retry_after: bool = False,
    wrap_http_error: bool = False,
) -> Any:
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                if decompress_gzip:
                    raw = _decompress_if_gzip(raw, resp.headers.get("Content-Encoding") or "")
                return json.loads(raw.decode())
        except urllib.error.HTTPError as exc:
            if exc.code in retryable_codes and attempt < retries:
                delay = backoff_base * (2**attempt)
                if honor_retry_after:
                    retry_after = _parse_retry_after_seconds(exc)
                    if retry_after is not None:
                        delay = max(delay, retry_after)
                with contextlib.suppress(Exception):
                    exc.close()
                time.sleep(delay)
                continue
            if wrap_http_error:
                detail = _extract_http_error_detail(exc)
                reason = f" {exc.reason}" if exc.reason else ""
                with contextlib.suppress(Exception):
                    exc.close()
                raise RuntimeError(f"HTTP {exc.code}{reason}{detail}") from None
            raise
        except (urllib.error.URLError, TimeoutError, OSError):
            if attempt < retries:
                time.sleep(backoff_base * (2**attempt))
                continue
            raise


def http_get_json(
    url: str,
    headers: dict[str, str] | None = None,
    timeout: int = HTTP_TIMEOUT,
    retries: int = 3,
    backoff_base: float = 3.0,
) -> Any:
    req_headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
    }
    if headers:
        req_headers.update(headers)
    return _http_request_json(
        url,
        method="GET",
        headers=req_headers,
        timeout=timeout,
        retries=retries,
        backoff_base=backoff_base,
        retryable_codes=RETRYABLE_HTTP_CODES,
        decompress_gzip=True,
        honor_retry_after=True,
        wrap_http_error=True,
    )


def http_post_json(
    url: str,
    payload: dict[str, Any],
    timeout: int = HTTP_TIMEOUT,
    retries: int = 2,
    backoff_base: float = 2.0,
) -> Any:
    body = json.dumps(payload, ensure_ascii=False).encode()
    return _http_request_json(
        url,
        method="POST",
        data=body,
        headers={
            "User-Agent": USER_AGENT,
            "Content-Type": "application/json; charset=utf-8",
            "Accept": "application/json",
        },
        timeout=timeout,
        retries=retries,
        backoff_base=backoff_base,
        retryable_codes=POST_RETRYABLE_HTTP_CODES,
    )


def compute_dew_point(temp_c: float, rh_pct: float) -> float:
    """Compute dew point (°C) via Magnus formula from air temperature and relative humidity."""
    rh = max(1.0, min(100.0, float(rh_pct)))
    temp = float(temp_c)
    gamma = (17.625 * temp) / (243.04 + temp) + math.log(rh / 100.0)
    return round((243.04 * gamma) / (17.625 - gamma), 1)


def beaufort_level(kmh: float) -> int:
    bounds = [1, 5, 11, 19, 28, 38, 49, 61, 74, 88, 102, 117]
    for idx, upper in enumerate(bounds):
        if kmh <= upper:
            return idx
    return 12


def pm25_to_cn_aqi(pm25: float | None) -> int | None:
    if pm25 is None:
        return None
    val = max(0.0, float(pm25))
    table = [
        (0.0, 35.0, 0, 50),
        (35.0, 75.0, 50, 100),
        (75.0, 115.0, 100, 150),
        (115.0, 150.0, 150, 200),
        (150.0, 250.0, 200, 300),
        (250.0, 350.0, 300, 400),
        (350.0, 500.0, 400, 500),
    ]
    for c_low, c_high, i_low, i_high in table:
        if val <= c_high:
            return round((i_high - i_low) / (c_high - c_low) * (val - c_low) + i_low)
    return 500


def aqi_category(aqi: int | None) -> str:
    if aqi is None:
        return "未知"
    if aqi <= 50:
        return "优"
    if aqi <= 100:
        return "良"
    if aqi <= 150:
        return "轻度污染"
    if aqi <= 200:
        return "中度污染"
    if aqi <= 300:
        return "重度污染"
    return "严重污染"


def fmt_int(val: float) -> str:
    n = int(round(val))
    return "0" if n == 0 else str(n)


def format_hour_ranges(hours: list[int], compact: bool = False) -> str:
    if not hours:
        return "无"
    sorted_h = sorted(set(hours))
    ranges: list[tuple[int, int]] = []
    start = prev = sorted_h[0]
    for h in sorted_h[1:]:
        if h == prev + 1:
            prev = h
        else:
            ranges.append((start, prev))
            start = prev = h
    ranges.append((start, prev))
    if compact:
        return "、".join(f"{s}–{e + 1}点" for s, e in ranges)
    return "、".join(f"{s:02d}:00–{e + 1:02d}:00" for s, e in ranges)


def clamp_percent(val: int) -> int:
    return max(0, min(100, val))


def safe_float(val: Any, default: float | None = None) -> float | None:
    if val is None or val == "":
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def safe_int(val: Any, default: int | None = None) -> int | None:
    f = safe_float(val, None)
    if f is None:
        return default
    return int(round(f))
