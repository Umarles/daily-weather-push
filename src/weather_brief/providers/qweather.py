"""QWeather (JWT EdDSA / API Key) overlay provider with official CMA warnings and AQI."""

from __future__ import annotations

import base64
import json
import time
import urllib.parse
from typing import Any

from weather_brief.models import WarningItem
from weather_brief.utils import (
    aqi_category,
    clamp_percent,
    http_get_json,
    log_provider_warning,
    safe_float,
    safe_int,
)


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def normalize_pem(raw_pem: str) -> str:
    pem = raw_pem.strip()
    if "\\n" in pem and "\n" not in pem:
        pem = pem.replace("\\n", "\n")
    return pem


def normalize_qweather_host(raw_host: str) -> str:
    host = raw_host.strip()
    if host.startswith("https://"):
        host = host[len("https://") :]
    elif host.startswith("http://"):
        host = host[len("http://") :]
    return host.rstrip("/")


def generate_qweather_jwt(
    project_id: str,
    key_id: str,
    private_key_pem: str,
    now_ts: int | None = None,
    ttl_seconds: int = 900,
    developer_id: str | None = None,
) -> str:
    """Sign a QWeather EdDSA (Ed25519) JWT per RFC 8037 & QWeather official spec."""
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives.serialization import load_pem_private_key
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError(
            "Missing 'cryptography' package required for QWeather JWT (pip install cryptography)."
        ) from exc

    pem_bytes = normalize_pem(private_key_pem).encode()
    key = load_pem_private_key(pem_bytes, password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("QWEATHER_PRIVATE_KEY must be an Ed25519 private key in PEM format.")

    ts = int(time.time()) if now_ts is None else int(now_ts)
    header = {"alg": "EdDSA", "kid": key_id.strip()}
    payload: dict[str, Any] = {}
    if developer_id and developer_id.strip():
        payload["iss"] = developer_id.strip()
    payload["sub"] = project_id.strip()
    payload["iat"] = ts - 30
    payload["exp"] = ts + ttl_seconds
    header_b64 = _b64url(json.dumps(header, separators=(",", ":"), ensure_ascii=False).encode())
    payload_b64 = _b64url(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode())
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    signature = key.sign(signing_input)
    return f"{header_b64}.{payload_b64}.{_b64url(signature)}"


def resolve_qweather_auth(
    host: str | None,
    project_id: str | None,
    key_id: str | None,
    private_key_pem: str | None,
    api_key: str | None,
    developer_id: str | None = None,
) -> tuple[str, dict[str, str]]:
    if not host:
        return "none", {}
    if project_id and key_id and private_key_pem:
        token = generate_qweather_jwt(
            project_id,
            key_id,
            private_key_pem,
            developer_id=developer_id,
        )
        return "jwt", {"Authorization": f"Bearer {token}"}
    if api_key:
        return "apikey", {"X-QW-Api-Key": api_key.strip()}
    return "none", {}


def _parse_qweather_hourly(hourly_resp: dict[str, Any], target_date: str) -> dict[int, dict[str, Any]]:
    hourly_overlay: dict[int, dict[str, Any]] = {}
    for item in hourly_resp.get("hourly") or []:
        fx_time = str(item.get("fxTime") or "")
        if not fx_time.startswith(target_date) or len(fx_time) < 13:
            continue
        hour = int(fx_time[11:13])
        entry: dict[str, Any] = {}
        temp = safe_float(item.get("temp"))
        if temp is not None:
            entry["temp"] = round(temp, 1)
        if item.get("text"):
            entry["weather_text"] = str(item["text"])
        wind_speed = safe_float(item.get("windSpeed"))
        if wind_speed is not None:
            entry["wind_speed"] = round(wind_speed, 1)
        wind_gust = safe_float(item.get("windGust"))
        if wind_gust is not None:
            entry["wind_gust"] = round(wind_gust, 1)
        pop = safe_int(item.get("pop"))
        if pop is not None:
            entry["rain_prob"] = clamp_percent(pop)
        precip = safe_float(item.get("precip"))
        if precip is not None:
            entry["rain_mm"] = round(max(precip, 0.0), 2)
        hum = safe_int(item.get("humidity"))
        if hum is not None:
            entry["humidity"] = clamp_percent(hum)
        hourly_overlay[hour] = entry
    return hourly_overlay


def _fetch_qweather_warnings(
    base: str,
    auth_headers: dict[str, str],
    lat: float,
    lon: float,
    loc_param: str,
    mask_logs: bool,
) -> list[WarningItem]:
    warnings: list[WarningItem] = []
    try:
        alert_v1_url = f"{base}/weatheralert/v1/current/{lat:.2f}/{lon:.2f}?lang=zh"
        alert_v1 = http_get_json(alert_v1_url, headers=auth_headers)
        for a in alert_v1.get("alerts") or []:
            if not isinstance(a, dict):
                continue
            event_type = a.get("eventType") if isinstance(a.get("eventType"), dict) else {}
            type_name = str(event_type.get("name") or "")
            title = str(a.get("headline") or type_name or "天气预警").strip()
            warnings.append(
                WarningItem(
                    id=str(a.get("id") or title),
                    title=title,
                    level=str(a.get("severity") or ""),
                    type_name=type_name,
                    text=str(a.get("description") or ""),
                )
            )
    except Exception:
        try:
            warn_url = f"{base}/v7/warning/now?location={urllib.parse.quote(loc_param)}&lang=zh"
            warn_resp = http_get_json(warn_url, headers=auth_headers)
            code = str(warn_resp.get("code") or "")
            if code not in ("200", "204"):
                raise RuntimeError(f"QWeather /v7/warning/now returned code={code}")
            if code == "200":
                for w in warn_resp.get("warning") or []:
                    status = str(w.get("status") or "Active").lower()
                    if status == "cancel":
                        continue
                    warnings.append(
                        WarningItem(
                            id=str(w.get("id") or w.get("title") or ""),
                            title=str(w.get("title") or "天气预警"),
                            level=str(w.get("level") or w.get("severity") or ""),
                            type_name=str(w.get("typeName") or ""),
                            text=str(w.get("text") or ""),
                        )
                    )
        except Exception as exc:
            log_provider_warning(
                "qweather",
                "warning",
                exc,
                mask_logs=mask_logs,
                plain_prefix="QWeather warning fetch failed",
            )
    return warnings


def _fetch_qweather_aqi(
    base: str,
    auth_headers: dict[str, str],
    lat: float,
    lon: float,
    loc_param: str,
    mask_logs: bool,
) -> tuple[int | None, str | None]:
    try:
        aq_v1_url = f"{base}/airquality/v1/current/{lat:.2f}/{lon:.2f}?lang=zh"
        aq_v1 = http_get_json(aq_v1_url, headers=auth_headers)
        indexes = aq_v1.get("indexes") or []
        chosen = next(
            (obj for obj in indexes if str(obj.get("code") or "").lower() in ("cn-mee", "qaqi")),
            indexes[0] if indexes else None,
        )
        if chosen:
            aqi_val = safe_int(chosen.get("aqi"))
            aqi_cat = str(chosen.get("category") or aqi_category(aqi_val)) if aqi_val is not None else None
            return aqi_val, aqi_cat
        return None, None
    except Exception:
        try:
            aq_v7_url = f"{base}/v7/air/now?location={urllib.parse.quote(loc_param)}&lang=zh"
            aq_v7 = http_get_json(aq_v7_url, headers=auth_headers)
            code = str(aq_v7.get("code") or "")
            if code not in ("200", "204"):
                raise RuntimeError(f"QWeather /v7/air/now returned code={code}")
            if code == "200" and isinstance(aq_v7.get("now"), dict):
                aqi_val = safe_int(aq_v7["now"].get("aqi"))
                aqi_cat = str(aq_v7["now"].get("category") or aqi_category(aqi_val)) if aqi_val is not None else None
                return aqi_val, aqi_cat
        except Exception as exc:
            log_provider_warning(
                "qweather",
                "air_quality",
                exc,
                mask_logs=mask_logs,
                plain_prefix="QWeather air quality fetch failed",
            )
        return None, None


def fetch_qweather_overlay(
    host: str,
    auth_headers: dict[str, str],
    lat: float,
    lon: float,
    target_date: str,
    mask_logs: bool = False,
) -> tuple[dict[int, dict[str, Any]], list[WarningItem], tuple[int | None, str | None]]:
    base = f"https://{normalize_qweather_host(host)}"
    loc_param = f"{lon:.2f},{lat:.2f}"

    hourly_url = f"{base}/v7/weather/24h?location={urllib.parse.quote(loc_param)}&lang=zh"
    hourly_resp = http_get_json(hourly_url, headers=auth_headers)
    if str(hourly_resp.get("code")) != "200":
        raise RuntimeError(f"QWeather /v7/weather/24h returned code={hourly_resp.get('code')}")

    hourly_overlay = _parse_qweather_hourly(hourly_resp, target_date)
    warnings = _fetch_qweather_warnings(base, auth_headers, lat, lon, loc_param, mask_logs)
    aqi_pair = _fetch_qweather_aqi(base, auth_headers, lat, lon, loc_param, mask_logs)
    return hourly_overlay, warnings, aqi_pair
