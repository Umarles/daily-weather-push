"""Shared HTTP, formatting, privacy redaction, and meteorological helpers."""

from __future__ import annotations

import gzip
import hashlib
import json
import math
import re
import socket
import ssl
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from typing import Any

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment]

USER_AGENT = "daily-weather-push/2.2.0 (+https://github.com)"
HTTP_TIMEOUT = 15
RETRYABLE_HTTP_CODES = {429, 500, 502, 503, 504}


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
    if ZoneInfo is not None:
        try:
            return datetime.now(ZoneInfo(tz_name))
        except Exception:
            pass
    return datetime.now(timezone(timedelta(hours=8)))


def _decompress_if_gzip(raw: bytes, encoding: str = "") -> bytes:
    if "gzip" in encoding.lower() or (len(raw) >= 2 and raw[:2] == b"\x1f\x8b"):
        try:
            return gzip.decompress(raw)
        except Exception:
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
    except Exception:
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


def _parse_retry_after_seconds(exc: urllib.error.HTTPError, max_seconds: float = 30.0) -> float | None:
    if not exc.headers:
        return None
    raw = str(exc.headers.get("Retry-After") or "").strip()
    if raw.isdigit():
        return min(float(raw), max_seconds)
    return None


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

    for attempt in range(retries + 1):
        req = urllib.request.Request(url, headers=req_headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = _decompress_if_gzip(resp.read(), resp.headers.get("Content-Encoding") or "")
                return json.loads(raw.decode())
        except urllib.error.HTTPError as exc:
            detail = _extract_http_error_detail(exc)
            if exc.code in RETRYABLE_HTTP_CODES and attempt < retries:
                delay = backoff_base * (2**attempt)
                retry_after = _parse_retry_after_seconds(exc)
                if retry_after is not None:
                    delay = max(delay, retry_after)
                time.sleep(delay)
                continue
            reason = f" {exc.reason}" if exc.reason else ""
            raise RuntimeError(f"HTTP {exc.code}{reason}{detail}") from None
        except (urllib.error.URLError, TimeoutError, OSError):
            if attempt < retries:
                time.sleep(backoff_base * (2**attempt))
                continue
            raise


def http_post_json(
    url: str,
    payload: dict[str, Any],
    timeout: int = HTTP_TIMEOUT,
    retries: int = 2,
    backoff_base: float = 2.0,
) -> Any:
    body = json.dumps(payload, ensure_ascii=False).encode()
    for attempt in range(retries + 1):
        req = urllib.request.Request(
            url,
            data=body,
            headers={
                "User-Agent": USER_AGENT,
                "Content-Type": "application/json; charset=utf-8",
                "Accept": "application/json",
            },
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read()
                return json.loads(raw.decode())
        except urllib.error.HTTPError as exc:
            if exc.code in (502, 503, 504) and attempt < retries:
                time.sleep(backoff_base * (2**attempt))
                continue
            raise
        except (urllib.error.URLError, TimeoutError, OSError):
            if attempt < retries:
                time.sleep(backoff_base * (2**attempt))
                continue
            raise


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
