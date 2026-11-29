#!/usr/bin/env python3
"""Daily weather decision briefing: QWeather (JWT EdDSA / API Key) + Open-Meteo fallback -> PushPlus."""

from __future__ import annotations

import argparse
import base64
import gzip
import hashlib
import html
import json
import os
import re
import smtplib
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from typing import Any

try:
    from zoneinfo import ZoneInfo
except ImportError:  # pragma: no cover
    ZoneInfo = None  # type: ignore[assignment]


USER_AGENT = "weather-brief/1.1 (+https://github.com)"
HTTP_TIMEOUT = 15

WMO_CODE_MAP: dict[int, str] = {
    0: "晴",
    1: "大部晴朗",
    2: "多云",
    3: "阴",
    45: "雾",
    48: "冻雾",
    51: "毛毛雨",
    53: "小阵雨",
    55: "细雨",
    56: "冻毛毛雨",
    57: "冻雨",
    61: "小雨",
    63: "中雨",
    65: "大雨",
    66: "小冻雨",
    67: "大冻雨",
    71: "小雪",
    73: "中雪",
    75: "大雪",
    77: "米雪",
    80: "阵雨",
    81: "中阵雨",
    82: "强阵雨",
    85: "阵雪",
    86: "强阵雪",
    95: "雷阵雨",
    96: "雷阵雨伴冰雹",
    99: "强雷暴冰雹",
}


@dataclass
class HourlyPoint:
    hour: int
    date_str: str
    temp: float
    feels_like: float
    weather_text: str
    wind_speed: float
    wind_gust: float
    uv_index: float
    rain_prob: int
    rain_mm: float
    pm25: float | None = None
    cn_aqi: int | None = None


@dataclass
class WarningItem:
    id: str
    title: str
    level: str
    type_name: str
    text: str


@dataclass
class WeatherBundle:
    location_key: str
    location_name: str
    location_hash: str
    date_str: str
    hourly: list[HourlyPoint]
    warnings: list[WarningItem] = field(default_factory=list)
    current_aqi: int | None = None
    current_aqi_category: str | None = None
    source_label: str = "Open-Meteo"
    source_code: str = "open-meteo"
    qweather_auth: str = "none"
    qweather_used: bool = False
    qweather_error: str | None = None


def is_truthy(val: str | None) -> bool:
    return (val or "").strip().lower() in ("1", "true", "yes", "on")


def sanitize_log_text(text: str, mask_logs: bool) -> str:
    if not mask_logs:
        return text
    cleaned = re.sub(r"https?://\S+", "<redacted-url>", text)
    cleaned = re.sub(r"-?\d+\.\d{2,}", "<redacted-num>", cleaned)
    return cleaned


def compute_location_hash(location_key: str, lat: float, lon: float) -> str:
    raw = f"{location_key}:{lat:.4f},{lon:.4f}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:12]


def get_local_now(tz_name: str) -> datetime:
    if ZoneInfo is not None:
        try:
            return datetime.now(ZoneInfo(tz_name))
        except Exception:
            pass
    return datetime.now(timezone(timedelta(hours=8)))


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def normalize_pem(raw_pem: str) -> str:
    pem = raw_pem.strip()
    if "\\n" in pem and "\n" not in pem:
        pem = pem.replace("\\n", "\n")
    return pem


def generate_qweather_jwt(
    project_id: str,
    key_id: str,
    private_key_pem: str,
    now_ts: int | None = None,
    ttl_seconds: int = 900,
) -> str:
    """Sign a QWeather EdDSA (Ed25519) JWT per RFC 8037 & QWeather official spec."""
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        from cryptography.hazmat.primitives.serialization import load_pem_private_key
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError(
            "Missing 'cryptography' package required for QWeather JWT (pip install cryptography)."
        ) from exc

    pem_bytes = normalize_pem(private_key_pem).encode("utf-8")
    key = load_pem_private_key(pem_bytes, password=None)
    if not isinstance(key, Ed25519PrivateKey):
        raise ValueError("QWEATHER_PRIVATE_KEY must be an Ed25519 private key in PEM format.")

    ts = int(time.time()) if now_ts is None else int(now_ts)
    header = {"alg": "EdDSA", "kid": key_id.strip()}
    payload = {
        "sub": project_id.strip(),
        "iat": ts - 30,
        "exp": ts + ttl_seconds,
    }
    header_b64 = _b64url(json.dumps(header, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    payload_b64 = _b64url(json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"))
    signing_input = f"{header_b64}.{payload_b64}".encode("ascii")
    signature = key.sign(signing_input)
    return f"{header_b64}.{payload_b64}.{_b64url(signature)}"


def resolve_qweather_auth(
    host: str | None,
    project_id: str | None,
    key_id: str | None,
    private_key_pem: str | None,
    api_key: str | None,
) -> tuple[str, dict[str, str]]:
    if not host:
        return "none", {}
    if project_id and key_id and private_key_pem:
        token = generate_qweather_jwt(project_id, key_id, private_key_pem)
        return "jwt", {"Authorization": f"Bearer {token}"}
    if api_key:
        return "apikey", {"X-QW-Api-Key": api_key.strip()}
    return "none", {}


def _decompress_if_gzip(raw: bytes, encoding: str = "") -> bytes:
    if "gzip" in encoding.lower() or (len(raw) >= 2 and raw[:2] == b"\x1f\x8b"):
        try:
            return gzip.decompress(raw)
        except Exception:
            return raw
    return raw


def http_get_json(url: str, headers: dict[str, str] | None = None, timeout: int = HTTP_TIMEOUT) -> Any:
    req_headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/json",
        "Accept-Encoding": "gzip",
    }
    if headers:
        req_headers.update(headers)
    req = urllib.request.Request(url, headers=req_headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = _decompress_if_gzip(resp.read(), resp.headers.get("Content-Encoding") or "")
            return json.loads(raw.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        detail = ""
        try:
            err_raw = _decompress_if_gzip(exc.read(), exc.headers.get("Content-Encoding") or "")
            err_json = json.loads(err_raw.decode("utf-8", errors="replace"))
            if isinstance(err_json, dict):
                err_obj = err_json.get("error") if isinstance(err_json.get("error"), dict) else err_json
                title = str(err_obj.get("title") or "").strip()
                msg = str(err_obj.get("detail") or err_obj.get("message") or "").strip()
                parts = [p for p in (title, msg) if p]
                if parts:
                    detail = f" ({': '.join(parts)})"
        except Exception:
            pass
        raise RuntimeError(f"HTTP {exc.code} {exc.reason}{detail}") from None


def http_post_json(url: str, payload: dict[str, Any], timeout: int = HTTP_TIMEOUT) -> Any:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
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
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
        return json.loads(raw.decode("utf-8"))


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


def normalize_qweather_host(raw_host: str) -> str:
    host = raw_host.strip()
    if host.startswith("https://"):
        host = host[len("https://") :]
    elif host.startswith("http://"):
        host = host[len("http://") :]
    return host.rstrip("/")


def resolve_location(
    cfg: dict[str, Any],
    cli_location: str = "",
    env: dict[str, str] | None = None,
) -> tuple[str, dict[str, Any]]:
    env_map = os.environ if env is None else env

    # 1. Single-location direct env override (highest precedence when lat & lon provided)
    direct_lat = (env_map.get("LOCATION_LAT") or "").strip()
    direct_lon = (env_map.get("LOCATION_LON") or "").strip()
    if direct_lat and direct_lon:
        direct_name = (env_map.get("LOCATION_NAME") or "自定义地点").strip()
        return "custom", {
            "name": direct_name,
            "lat": float(direct_lat),
            "lon": float(direct_lon),
        }

    # 2. Merge private LOCATIONS_JSON secret over config.json locations
    locations: dict[str, Any] = dict(cfg.get("locations") or {})
    secret_loc_keys: list[str] = []
    locations_json = (env_map.get("LOCATIONS_JSON") or "").strip()
    if locations_json:
        parsed = json.loads(locations_json)
        if not isinstance(parsed, dict):
            raise ValueError("LOCATIONS_JSON must be a JSON object mapping keys to {name, lat, lon}.")
        for k, v in parsed.items():
            if not isinstance(v, dict) or "lat" not in v or "lon" not in v:
                raise ValueError(f"Invalid location entry '{k}' in LOCATIONS_JSON.")
            locations[str(k)] = {
                "name": str(v.get("name") or k),
                "lat": float(v["lat"]),
                "lon": float(v["lon"]),
            }
            secret_loc_keys.append(str(k))

    active = (cli_location or env_map.get("ACTIVE_LOCATION") or "").strip()
    if not active:
        if secret_loc_keys:
            active = secret_loc_keys[0]
        else:
            active = str(cfg.get("active_location") or "beijing").strip()

    if active not in locations:
        raise ValueError("Selected location key not found in config.json or LOCATIONS_JSON.")
    return active, locations[active]


def adjust_uv_for_clouds(uv: float, clear_uv: float | None, cloud_cover: float | None) -> float:
    """Apply conservative cloud attenuation when coarse UV model misses heavy local cloud cover."""
    val = max(0.0, float(uv))
    if val <= 0.0 or cloud_cover is None or cloud_cover <= 50.0:
        return round(val, 1)
    # Only adjust when upstream UV did not already attenuate relative to clear-sky UV
    if clear_uv is not None and clear_uv > 0.0 and (clear_uv - val) >= 0.15:
        return round(val, 1)
    frac = min(100.0, max(0.0, float(cloud_cover))) / 100.0
    factor = 1.0 - 0.55 * (frac * frac)
    return round(val * factor, 1)


def fetch_open_meteo(
    lat: float,
    lon: float,
    tz_name: str,
    target_date: str,
    mask_logs: bool = False,
) -> dict[int, HourlyPoint]:
    forecast_params = urllib.parse.urlencode(
        {
            "latitude": f"{lat:.4f}",
            "longitude": f"{lon:.4f}",
            "hourly": ",".join(
                [
                    "temperature_2m",
                    "apparent_temperature",
                    "precipitation_probability",
                    "precipitation",
                    "weather_code",
                    "cloud_cover",
                    "wind_speed_10m",
                    "wind_gusts_10m",
                    "uv_index",
                    "uv_index_clear_sky",
                ]
            ),
            "wind_speed_unit": "kmh",
            "timezone": tz_name,
            "forecast_days": 2,
        }
    )
    forecast_url = f"https://api.open-meteo.com/v1/forecast?{forecast_params}"
    data = http_get_json(forecast_url)
    hourly_data = data.get("hourly") or {}
    times = hourly_data.get("time") or []

    pm25_by_time: dict[str, float] = {}
    cams_uv_by_time: dict[str, float] = {}
    cams_clear_uv_by_time: dict[str, float] = {}
    try:
        aq_params = urllib.parse.urlencode(
            {
                "latitude": f"{lat:.4f}",
                "longitude": f"{lon:.4f}",
                "hourly": "pm2_5,uv_index,uv_index_clear_sky",
                "timezone": tz_name,
                "forecast_days": 2,
            }
        )
        aq_url = f"https://air-quality-api.open-meteo.com/v1/air-quality?{aq_params}"
        aq_data = http_get_json(aq_url)
        aq_hourly = aq_data.get("hourly") or {}
        aq_times = aq_hourly.get("time") or []
        aq_pm = aq_hourly.get("pm2_5") or []
        aq_uv = aq_hourly.get("uv_index") or []
        aq_clear = aq_hourly.get("uv_index_clear_sky") or []
        for idx, t_str in enumerate(aq_times):
            if idx < len(aq_pm) and aq_pm[idx] is not None:
                pm25_by_time[t_str] = float(aq_pm[idx])
            if idx < len(aq_uv) and aq_uv[idx] is not None:
                cams_uv_by_time[t_str] = float(aq_uv[idx])
            if idx < len(aq_clear) and aq_clear[idx] is not None:
                cams_clear_uv_by_time[t_str] = float(aq_clear[idx])
    except Exception as exc:
        print(
            f"[warn] Open-Meteo air quality fetch failed: {sanitize_log_text(str(exc), mask_logs)}",
            file=sys.stderr,
        )

    points: dict[int, HourlyPoint] = {}
    temps = hourly_data.get("temperature_2m") or []
    feels = hourly_data.get("apparent_temperature") or []
    probs = hourly_data.get("precipitation_probability") or []
    precips = hourly_data.get("precipitation") or []
    codes = hourly_data.get("weather_code") or []
    clouds = hourly_data.get("cloud_cover") or []
    speeds = hourly_data.get("wind_speed_10m") or []
    gusts = hourly_data.get("wind_gusts_10m") or []
    uvs = hourly_data.get("uv_index") or []
    clear_uvs = hourly_data.get("uv_index_clear_sky") or []

    for idx, t_str in enumerate(times):
        if not t_str.startswith(target_date):
            continue
        hour = int(t_str[11:13])
        temp = float(temps[idx]) if idx < len(temps) and temps[idx] is not None else 0.0
        feel = float(feels[idx]) if idx < len(feels) and feels[idx] is not None else temp
        prob = int(round(probs[idx])) if idx < len(probs) and probs[idx] is not None else 0
        rain_mm = float(precips[idx]) if idx < len(precips) and precips[idx] is not None else 0.0
        code = int(codes[idx]) if idx < len(codes) and codes[idx] is not None else 0
        cloud = float(clouds[idx]) if idx < len(clouds) and clouds[idx] is not None else None
        speed = float(speeds[idx]) if idx < len(speeds) and speeds[idx] is not None else 0.0
        gust = float(gusts[idx]) if idx < len(gusts) and gusts[idx] is not None else speed
        if t_str in cams_uv_by_time:
            raw_uv = cams_uv_by_time[t_str]
            raw_clear = cams_clear_uv_by_time.get(t_str)
        else:
            raw_uv = float(uvs[idx]) if idx < len(uvs) and uvs[idx] is not None else 0.0
            raw_clear = float(clear_uvs[idx]) if idx < len(clear_uvs) and clear_uvs[idx] is not None else None
        uv = adjust_uv_for_clouds(raw_uv, raw_clear, cloud)
        pm25 = pm25_by_time.get(t_str)
        points[hour] = HourlyPoint(
            hour=hour,
            date_str=target_date,
            temp=round(temp, 1),
            feels_like=round(feel, 1),
            weather_text=WMO_CODE_MAP.get(code, "多云"),
            wind_speed=round(speed, 1),
            wind_gust=round(max(gust, speed), 1),
            uv_index=uv,
            rain_prob=max(0, min(100, prob)),
            rain_mm=round(max(rain_mm, 0.0), 2),
            pm25=round(pm25, 1) if pm25 is not None else None,
            cn_aqi=pm25_to_cn_aqi(pm25),
        )
    return points


def _safe_float(val: Any, default: float | None = None) -> float | None:
    if val is None or val == "":
        return default
    try:
        return float(val)
    except (TypeError, ValueError):
        return default


def _safe_int(val: Any, default: int | None = None) -> int | None:
    f = _safe_float(val, None)
    if f is None:
        return default
    return int(round(f))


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

    # 1. Hourly forecast (/v7/weather/24h)
    hourly_url = f"{base}/v7/weather/24h?location={urllib.parse.quote(loc_param)}&lang=zh"
    hourly_resp = http_get_json(hourly_url, headers=auth_headers)
    if str(hourly_resp.get("code")) != "200":
        raise RuntimeError(f"QWeather /v7/weather/24h returned code={hourly_resp.get('code')}")

    hourly_overlay: dict[int, dict[str, Any]] = {}
    for item in hourly_resp.get("hourly") or []:
        fx_time = str(item.get("fxTime") or "")
        if not fx_time.startswith(target_date):
            continue
        hour = int(fx_time[11:13])
        entry: dict[str, Any] = {}
        temp = _safe_float(item.get("temp"))
        if temp is not None:
            entry["temp"] = round(temp, 1)
        if item.get("text"):
            entry["weather_text"] = str(item["text"])
        wind_speed = _safe_float(item.get("windSpeed"))
        if wind_speed is not None:
            entry["wind_speed"] = round(wind_speed, 1)
        wind_gust = _safe_float(item.get("windGust"))
        if wind_gust is not None:
            entry["wind_gust"] = round(wind_gust, 1)
        pop = _safe_int(item.get("pop"))
        if pop is not None:
            entry["rain_prob"] = max(0, min(100, pop))
        precip = _safe_float(item.get("precip"))
        if precip is not None:
            entry["rain_mm"] = round(max(precip, 0.0), 2)
        hourly_overlay[hour] = entry

    # 2. Official weather warnings (best-effort)
    warnings: list[WarningItem] = []
    try:
        warn_url = f"{base}/v7/warning/now?location={urllib.parse.quote(loc_param)}&lang=zh"
        warn_resp = http_get_json(warn_url, headers=auth_headers)
        if str(warn_resp.get("code")) == "200":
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
        print(
            f"[warn] QWeather warning fetch failed: {sanitize_log_text(str(exc), mask_logs)}",
            file=sys.stderr,
        )

    # 3. Official air quality (v1 first, then v7 fallback; best-effort)
    aqi_val: int | None = None
    aqi_cat: str | None = None
    try:
        aq_v1_url = f"{base}/airquality/v1/current/{lat:.2f}/{lon:.2f}?lang=zh"
        aq_v1 = http_get_json(aq_v1_url, headers=auth_headers)
        indexes = aq_v1.get("indexes") or []
        chosen = None
        for idx_obj in indexes:
            if str(idx_obj.get("code") or "").lower() in ("cn-mee", "qaqi"):
                chosen = idx_obj
                break
        if chosen is None and indexes:
            chosen = indexes[0]
        if chosen:
            aqi_val = _safe_int(chosen.get("aqi"))
            aqi_cat = str(chosen.get("category") or aqi_category(aqi_val))
    except Exception:
        try:
            aq_v7_url = f"{base}/v7/air/now?location={urllib.parse.quote(loc_param)}&lang=zh"
            aq_v7 = http_get_json(aq_v7_url, headers=auth_headers)
            if str(aq_v7.get("code")) == "200" and isinstance(aq_v7.get("now"), dict):
                aqi_val = _safe_int(aq_v7["now"].get("aqi"))
                aqi_cat = str(aq_v7["now"].get("category") or aqi_category(aqi_val))
        except Exception as exc:
            print(
                f"[warn] QWeather air quality fetch failed: {sanitize_log_text(str(exc), mask_logs)}",
                file=sys.stderr,
            )

    return hourly_overlay, warnings, (aqi_val, aqi_cat)


def build_weather_bundle(
    location_key: str,
    loc_cfg: dict[str, Any],
    tz_name: str,
    target_date: str,
    qweather_host: str | None = None,
    qweather_project_id: str | None = None,
    qweather_key_id: str | None = None,
    qweather_private_key: str | None = None,
    qweather_api_key: str | None = None,
    mask_logs: bool = False,
) -> WeatherBundle:
    lat = float(loc_cfg["lat"])
    lon = float(loc_cfg["lon"])
    name = str(loc_cfg["name"])
    loc_hash = compute_location_hash(location_key, lat, lon)

    om_points = fetch_open_meteo(lat, lon, tz_name, target_date, mask_logs=mask_logs)
    if not om_points:
        raise RuntimeError(f"Open-Meteo returned no hourly data for {target_date}")

    warnings: list[WarningItem] = []
    qweather_used = False
    qweather_error: str | None = None
    qweather_auth = "none"
    current_aqi: int | None = None
    current_aqi_cat: str | None = None

    if qweather_host and ((qweather_project_id and qweather_key_id and qweather_private_key) or qweather_api_key):
        try:
            qweather_auth, auth_headers = resolve_qweather_auth(
                qweather_host,
                qweather_project_id,
                qweather_key_id,
                qweather_private_key,
                qweather_api_key,
            )
            qw_overlay, warnings, (current_aqi, current_aqi_cat) = fetch_qweather_overlay(
                qweather_host,
                auth_headers,
                lat,
                lon,
                target_date,
                mask_logs=mask_logs,
            )
            if qw_overlay:
                qweather_used = True
                for hour, patch in qw_overlay.items():
                    if hour not in om_points:
                        continue
                    pt = om_points[hour]
                    if "temp" in patch:
                        delta = patch["temp"] - pt.temp
                        pt.temp = patch["temp"]
                        pt.feels_like = round(pt.feels_like + delta, 1)
                    if "weather_text" in patch:
                        pt.weather_text = patch["weather_text"]
                    if "wind_speed" in patch:
                        pt.wind_speed = patch["wind_speed"]
                        pt.wind_gust = round(max(pt.wind_gust, pt.wind_speed), 1)
                    if "wind_gust" in patch:
                        pt.wind_gust = patch["wind_gust"]
                    if "rain_prob" in patch:
                        pt.rain_prob = patch["rain_prob"]
                    if "rain_mm" in patch:
                        pt.rain_mm = patch["rain_mm"]
        except Exception as exc:
            qweather_error = sanitize_log_text(str(exc), mask_logs)
            print(f"[warn] QWeather failed, falling back to Open-Meteo: {qweather_error}", file=sys.stderr)

    ordered = [om_points[h] for h in sorted(om_points.keys())]
    if current_aqi is None:
        aqi_samples = [p.cn_aqi for p in ordered if 8 <= p.hour <= 22 and p.cn_aqi is not None]
        if aqi_samples:
            current_aqi = round(sum(aqi_samples) / len(aqi_samples))
            current_aqi_cat = aqi_category(current_aqi)

    if qweather_used:
        auth_tag = "JWT" if qweather_auth == "jwt" else "API Key"
        source_label = f"和风天气({auth_tag}) + Open-Meteo 补齐逐小时阵风/UV/体感"
        source_code = "qweather+open-meteo"
    elif qweather_error:
        source_label = "Open-Meteo（和风接口异常已自动兜底）"
        source_code = "open-meteo-fallback"
    else:
        source_label = "Open-Meteo"
        source_code = "open-meteo"

    return WeatherBundle(
        location_key=location_key,
        location_name=name,
        location_hash=loc_hash,
        date_str=target_date,
        hourly=ordered,
        warnings=warnings,
        current_aqi=current_aqi,
        current_aqi_category=current_aqi_cat,
        source_label=source_label,
        source_code=source_code,
        qweather_auth=qweather_auth,
        qweather_used=qweather_used,
        qweather_error=qweather_error,
    )


def _fmt_int(val: float) -> str:
    n = int(round(val))
    return "0" if n == 0 else str(n)


def format_hour_ranges(hours: list[int]) -> str:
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
    return "、".join(f"{s:02d}:00–{e + 1:02d}:00" for s, e in ranges)


def clothing_advice(min_feels: float, max_feels: float, swing_warn: float) -> str:
    if max_feels <= 5:
        base = "羽绒服/厚棉服 + 保暖内搭"
    elif max_feels <= 12:
        base = "厚外套/轻羽绒 + 卫衣或毛衣"
    elif max_feels <= 18:
        base = "防风夹克/薄外套 + 长袖内搭"
    elif max_feels <= 24:
        base = "长袖/薄卫衣，早晚备薄外套"
    elif max_feels <= 29:
        base = "短袖为主，室内外温差看空调"
    else:
        base = "清凉透气短袖，注意防暑补水"

    swing = round(max_feels) - round(min_feels)
    if swing >= swing_warn:
        return f"{base}（体感温差 {swing}℃，建议方便穿脱的叠穿）"
    return base


def select_hours(hourly: list[HourlyPoint], start_h: int, end_h: int) -> list[HourlyPoint]:
    return [p for p in hourly if start_h <= p.hour <= end_h]


def summarize_period(points: list[HourlyPoint]) -> dict[str, Any]:
    if not points:
        return {
            "min_temp": 0.0,
            "max_temp": 0.0,
            "min_feels": 0.0,
            "max_feels": 0.0,
            "max_wind": 0.0,
            "max_gust": 0.0,
            "max_gust_hour": 0,
            "min_uv": 0.0,
            "max_uv": 0.0,
            "max_uv_hour": 0,
            "max_rain_prob": 0,
            "total_rain_mm": 0.0,
            "max_aqi": None,
            "main_weather": "-",
        }
    max_gust_pt = max(points, key=lambda p: p.wind_gust)
    max_uv_pt = max(points, key=lambda p: p.uv_index)
    aqis = [p.cn_aqi for p in points if p.cn_aqi is not None]
    rainy_texts = [p.weather_text for p in points if any(k in p.weather_text for k in ("雨", "雪", "雷", "雹"))]
    if rainy_texts:
        main_weather = max(set(rainy_texts), key=rainy_texts.count)
    else:
        texts = [p.weather_text for p in points]
        main_weather = max(set(texts), key=texts.count)

    return {
        "min_temp": round(min(p.temp for p in points), 1),
        "max_temp": round(max(p.temp for p in points), 1),
        "min_feels": round(min(p.feels_like for p in points), 1),
        "max_feels": round(max(p.feels_like for p in points), 1),
        "max_wind": round(max(p.wind_speed for p in points), 1),
        "max_gust": round(max_gust_pt.wind_gust, 1),
        "max_gust_hour": max_gust_pt.hour,
        "min_uv": round(min(p.uv_index for p in points), 1),
        "max_uv": round(max_uv_pt.uv_index, 1),
        "max_uv_hour": max_uv_pt.hour,
        "max_rain_prob": max(p.rain_prob for p in points),
        "total_rain_mm": round(sum(p.rain_mm for p in points), 1),
        "max_aqi": max(aqis) if aqis else None,
        "main_weather": main_weather,
    }


def evaluate_running(bundle: WeatherBundle, thresholds: dict[str, Any]) -> str:
    start_h = int(thresholds.get("run_start_hour", 17))
    end_h = int(thresholds.get("run_end_hour", 22))
    rain_prob_min = int(thresholds.get("rain_prob_min", 40))
    rain_mm_min = float(thresholds.get("rain_mm_min", 0.1))
    gust_warn = float(thresholds.get("gust_umbrella_warn", 29))
    aqi_good = int(thresholds.get("run_aqi_good", 100))
    aqi_bad = int(thresholds.get("run_aqi_bad", 150))

    run_pts = select_hours(bundle.hourly, start_h, end_h)
    if not run_pts:
        return "傍晚时段数据缺失"

    rainy = [p for p in run_pts if p.rain_prob >= rain_prob_min or p.rain_mm >= rain_mm_min]
    max_gust = max(p.wind_gust for p in run_pts)
    min_feels = min(p.feels_like for p in run_pts)
    max_feels = max(p.feels_like for p in run_pts)
    run_aqis = [p.cn_aqi for p in run_pts if p.cn_aqi is not None]
    eff_aqi = max(run_aqis) if run_aqis else bundle.current_aqi

    reasons: list[str] = []
    bad = False
    caution = False

    if rainy:
        if len(rainy) == len(run_pts):
            bad = True
            reasons.append("全程有雨")
        else:
            caution = True
            reasons.append(f"{format_hour_ranges([p.hour for p in rainy])}有雨")
    if max_gust >= gust_warn:
        caution = True
        reasons.append(f"阵风偏大({max_gust:.0f} km/h/{beaufort_level(max_gust)}级)")
    if eff_aqi is not None and eff_aqi > aqi_bad:
        bad = True
        reasons.append(f"AQI {eff_aqi}({aqi_category(eff_aqi)})")
    elif eff_aqi is not None and eff_aqi > aqi_good:
        caution = True
        reasons.append(f"AQI {eff_aqi}({aqi_category(eff_aqi)})")
    if min_feels <= 2:
        caution = True
        reasons.append(f"偏冷(体感{_fmt_int(min_feels)}℃)")
    elif max_feels >= 31:
        caution = True
        reasons.append(f"偏闷热(体感{_fmt_int(max_feels)}℃)")

    dry_good = [
        p for p in run_pts if p.rain_prob < rain_prob_min and p.rain_mm < rain_mm_min and p.wind_gust < gust_warn
    ]
    aqi_str = f"AQI {eff_aqi}({aqi_category(eff_aqi)})" if eff_aqi is not None else "AQI 未知"

    if bad:
        return f"**不建议**（{'，'.join(reasons)}）"
    if caution:
        slot_hint = f"，可挑 {format_hour_ranges([p.hour for p in dry_good])}" if dry_good and rainy else ""
        return f"**凑合/注意**（{'，'.join(reasons)}{slot_hint}；体感 {_fmt_int(min_feels)}–{_fmt_int(max_feels)}℃）"
    return f"**适宜**（无雨微风，阵风≤{max_gust:.0f} km/h，体感 {_fmt_int(min_feels)}–{_fmt_int(max_feels)}℃，{aqi_str}）"


def _hash_warning_key(w: WarningItem) -> str:
    return hashlib.sha256((w.id or w.title).encode("utf-8")).hexdigest()[:12]


def build_snapshot(bundle: WeatherBundle, thresholds: dict[str, Any]) -> dict[str, Any]:
    aft_start = int(thresholds.get("afternoon_start_hour", 12))
    day_end = int(thresholds.get("day_end_hour", 23))
    aft_pts = select_hours(bundle.hourly, aft_start, day_end)
    aft_sum = summarize_period(aft_pts)
    return {
        "date": bundle.date_str,
        "location_hash": bundle.location_hash,
        "source_code": bundle.source_code,
        "afternoon": aft_sum,
        "warning_hashes": sorted({_hash_warning_key(w) for w in bundle.warnings}),
    }


def compare_noon_snapshot(
    morning_snap: dict[str, Any] | None,
    current_bundle: WeatherBundle,
    thresholds: dict[str, Any],
) -> tuple[bool, list[str], dict[str, Any]]:
    diff_cfg = thresholds.get("noon_diff") or {}
    rain_prob_jump = int(diff_cfg.get("rain_prob_jump", 20))
    rain_prob_cross = int(diff_cfg.get("rain_prob_cross", 40))
    rain_mm_new = float(diff_cfg.get("rain_mm_new", 0.5))
    gust_cross = float(diff_cfg.get("gust_cross", 29))
    gust_jump = float(diff_cfg.get("gust_jump", 10))
    uv_cross = float(diff_cfg.get("uv_cross", 3.0))
    feels_drop = float(diff_cfg.get("feels_drop", 4.0))

    now_snap = build_snapshot(current_bundle, thresholds)
    aft_now = now_snap["afternoon"]
    reasons: list[str] = []

    snap_matches = (
        morning_snap is not None
        and morning_snap.get("date") == current_bundle.date_str
        and morning_snap.get("location_hash") == current_bundle.location_hash
    )

    if snap_matches and morning_snap is not None:
        aft_old = morning_snap.get("afternoon") or {}
        old_rain_prob = int(aft_old.get("max_rain_prob", 0))
        old_rain_mm = float(aft_old.get("total_rain_mm", 0.0))
        old_gust = float(aft_old.get("max_gust", 0.0))
        old_uv = float(aft_old.get("max_uv", 0.0))
        old_min_feels = float(aft_old.get("min_feels", aft_now["min_feels"]))
        old_warn_hashes = set(morning_snap.get("warning_hashes") or [])

        rain_crossed = (
            old_rain_prob < rain_prob_cross
            and aft_now["max_rain_prob"] >= rain_prob_cross
            and (aft_now["max_rain_prob"] - old_rain_prob) >= rain_prob_jump
        )
        rain_mm_appeared = old_rain_mm < 0.1 and aft_now["total_rain_mm"] >= rain_mm_new
        if rain_crossed or rain_mm_appeared:
            reasons.append(
                f"☔ **下午降雨风险上升**：降水概率 {old_rain_prob}% → **{aft_now['max_rain_prob']}%**（预计雨量 {old_rain_mm:.1f} → **{aft_now['total_rain_mm']:.1f} mm**）"
            )

        gust_crossed = old_gust < gust_cross and aft_now["max_gust"] >= gust_cross
        gust_spiked = (aft_now["max_gust"] - old_gust) >= gust_jump and aft_now["max_gust"] >= 24
        if gust_crossed or gust_spiked:
            reasons.append(
                f"💨 **下午阵风增强**：最大阵风 {old_gust:.0f} → **{aft_now['max_gust']:.0f} km/h**（{beaufort_level(aft_now['max_gust'])}级 @ {aft_now['max_gust_hour']:02d}:00）"
            )

        if old_uv < uv_cross and aft_now["max_uv"] >= uv_cross:
            reasons.append(
                f"☀️ **下午紫外线跨过防晒线**：最高 UVI {old_uv:.1f} → **{aft_now['max_uv']:.1f}**（@ {aft_now['max_uv_hour']:02d}:00），建议补涂防晒"
            )

        drop = old_min_feels - aft_now["min_feels"]
        if drop >= feels_drop:
            reasons.append(
                f"🧥 **下午/晚间体感明显转冷**：最低体感 {_fmt_int(old_min_feels)}℃ → **{_fmt_int(aft_now['min_feels'])}℃**（降幅 {drop:.1f}℃）"
            )

        new_warns = [w for w in current_bundle.warnings if _hash_warning_key(w) not in old_warn_hashes]
        for w in new_warns:
            reasons.append(f"⚠️ **新增官方预警**：{w.title}")
    else:
        if aft_now["max_rain_prob"] >= max(50, rain_prob_cross) or aft_now["total_rain_mm"] >= rain_mm_new:
            reasons.append(
                f"☔ **下午有降雨风险**：最高概率 **{aft_now['max_rain_prob']}%**，预计雨量 **{aft_now['total_rain_mm']:.1f} mm**"
            )
        if aft_now["max_gust"] >= gust_cross:
            reasons.append(
                f"💨 **下午阵风偏大**：最高 **{aft_now['max_gust']:.0f} km/h**（{beaufort_level(aft_now['max_gust'])}级 @ {aft_now['max_gust_hour']:02d}:00）"
            )
        for w in current_bundle.warnings:
            reasons.append(f"⚠️ **官方预警生效中**：{w.title}")

    return bool(reasons), reasons, now_snap


def render_period_table(bundle: WeatherBundle, segments: list[tuple[str, int, int]]) -> str:
    lines = [
        "| 时段 | 天气 / 温度(体感) | 阵风 | UV | 降水 |",
        "| :--- | :--- | :--- | :--- | :--- |",
    ]
    for label, s_h, e_h in segments:
        pts = select_hours(bundle.hourly, s_h, e_h)
        if not pts:
            continue
        sm = summarize_period(pts)
        temp_str = (
            f"{sm['main_weather']} {_fmt_int(sm['min_temp'])}–{_fmt_int(sm['max_temp'])}℃"
            f"({_fmt_int(sm['min_feels'])}–{_fmt_int(sm['max_feels'])}℃)"
        )
        gust_str = f"{sm['max_gust']:.0f}km/h({beaufort_level(sm['max_gust'])}级)"
        if sm["max_uv"] < 0.1:
            uv_str = "0"
        elif sm["max_uv"] - sm["min_uv"] >= 1.0:
            uv_str = f"{sm['min_uv']:.1f}–{sm['max_uv']:.1f}"
        else:
            uv_str = f"{sm['max_uv']:.1f}"
        rain_str = f"{sm['max_rain_prob']}%" + (f"/{sm['total_rain_mm']:.1f}mm" if sm["total_rain_mm"] >= 0.1 else "")
        lines.append(f"| {label} | {temp_str} | {gust_str} | {uv_str} | {rain_str} |")
    return "\n".join(lines)


def render_morning_brief(bundle: WeatherBundle, thresholds: dict[str, Any]) -> tuple[str, str]:
    day_start = int(thresholds.get("day_start_hour", 8))
    day_end = int(thresholds.get("day_end_hour", 23))
    rain_prob_min = int(thresholds.get("rain_prob_min", 40))
    rain_mm_min = float(thresholds.get("rain_mm_min", 0.1))
    gust_warn = float(thresholds.get("gust_umbrella_warn", 29))
    gust_severe = float(thresholds.get("gust_severe", 39))
    uv_min = float(thresholds.get("uv_sunscreen_min", 3.0))
    swing_warn = float(thresholds.get("temp_swing_layer_warn", 10.0))

    day_pts = select_hours(bundle.hourly, day_start, day_end)
    sm = summarize_period(day_pts)

    rain_hours = [p.hour for p in day_pts if p.rain_prob >= rain_prob_min or p.rain_mm >= rain_mm_min]
    uv_hours = [p.hour for p in day_pts if p.uv_index >= uv_min]

    if rain_hours:
        umbrella_line = (
            f"**建议带伞**：{format_hour_ranges(rain_hours)}有雨（最高概率 {sm['max_rain_prob']}%，累计 {sm['total_rain_mm']:.1f} mm）"
        )
        title_rain = "带伞"
    else:
        umbrella_line = f"**无需带伞**（全天降水概率最高 {sm['max_rain_prob']}%）"
        title_rain = "无雨"

    gust_lv = beaufort_level(sm["max_gust"])
    if sm["max_gust"] >= gust_severe:
        wind_note = f"；⚠️ 阵风 **{sm['max_gust']:.0f} km/h（{gust_lv}级 @ {sm['max_gust_hour']:02d}:00）**，大风难打伞，换防风外套"
    elif sm["max_gust"] >= gust_warn:
        wind_note = f"；阵风 **{sm['max_gust']:.0f} km/h（{gust_lv}级 @ {sm['max_gust_hour']:02d}:00）**，风口慎撑伞"
    else:
        wind_note = f"；风力温和（持续风≤{sm['max_wind']:.0f}，最大阵风 {sm['max_gust']:.0f} km/h/{gust_lv}级）"
    umbrella_full = umbrella_line + wind_note

    if uv_hours:
        uv_full = f"**需要防晒**：{format_hour_ranges(uv_hours)} UVI ≥ {uv_min:g}（峰值 **{sm['max_uv']:.1f}** @ {sm['max_uv_hour']:02d}:00）"
        title_uv = f"防晒(UV{sm['max_uv']:.0f})"
    else:
        uv_full = f"**无需防晒**：全天最高 UVI {sm['max_uv']:.1f}（< {uv_min:g}）"
        title_uv = "免防晒"

    cloth_text = clothing_advice(sm["min_feels"], sm["max_feels"], swing_warn)
    cloth_full = (
        f"气温 {_fmt_int(sm['min_temp'])}–{_fmt_int(sm['max_temp'])}℃ / "
        f"体感 **{_fmt_int(sm['min_feels'])}–{_fmt_int(sm['max_feels'])}℃**；{cloth_text}"
    )

    run_full = evaluate_running(bundle, thresholds)

    short_date = bundle.date_str[5:]
    warn_prefix = "⚠️ " if bundle.warnings else ""
    title = (
        f"{warn_prefix}{short_date} {bundle.location_name} | {sm['main_weather']} "
        f"{_fmt_int(sm['min_temp'])}~{_fmt_int(sm['max_temp'])}℃ | {title_rain} | {title_uv}"
    )

    sections: list[str] = [f"### {bundle.location_name} 今日天气决策（{bundle.date_str}）"]
    if bundle.warnings:
        warn_lines = [f"- ⚠️ **{w.title}**" for w in bundle.warnings]
        sections.append("#### 官方气象预警\n" + "\n".join(warn_lines))

    sections.append(
        "\n".join(
            [
                "#### 今日一眼结论",
                f"- ☔ **伞与风**：{umbrella_full}",
                f"- ☀️ **防晒**：{uv_full}",
                f"- 🧥 **穿衣**：{cloth_full}",
                f"- 🏃 **傍晚跑步（17–22点）**：{run_full}",
            ]
        )
    )

    table_md = render_period_table(
        bundle,
        [("早 08–11", 8, 11), ("午 12–16", 12, 16), ("晚 17–23", 17, 23)],
    )
    sections.append("#### 分时段明细\n" + table_md)

    aqi_footer = (
        f"空气质量：AQI {bundle.current_aqi}（{bundle.current_aqi_category or aqi_category(bundle.current_aqi)}）"
        if bundle.current_aqi is not None
        else "空气质量：暂缺"
    )
    sections.append(f"> {aqi_footer} | 数据源：{bundle.source_label}")
    return title, "\n\n".join(sections)


def render_noon_alert(
    bundle: WeatherBundle,
    reasons: list[str],
    thresholds: dict[str, Any],
) -> tuple[str, str]:
    short_date = bundle.date_str[5:]
    title = f"⚠️ 午间变盘 | {short_date} {bundle.location_name} 下午天气有明显变化"
    table_md = render_period_table(
        bundle,
        [("午 12–16", 12, 16), ("晚 17–23", 17, 23)],
    )
    run_full = evaluate_running(bundle, thresholds)
    content = "\n\n".join(
        [
            f"### {bundle.location_name} 午间复核提醒（{bundle.date_str}）",
            "#### 相比早报的显著变化\n" + "\n".join(f"- {r}" for r in reasons),
            f"#### 傍晚跑步更新（17–22点）\n- {run_full}",
            "#### 午后最新分时段\n" + table_md,
            f"> 数据源：{bundle.source_label}",
        ]
    )
    return title, content


def send_pushplus(token: str, title: str, content: str) -> dict[str, Any]:
    resp = http_post_json(
        "https://www.pushplus.plus/send",
        {
            "token": token.strip(),
            "title": title,
            "content": content,
            "template": "markdown",
        },
    )
    if resp.get("code") != 200:
        raise RuntimeError(f"PushPlus send failed: code={resp.get('code')} msg={resp.get('msg')}")
    return resp


def send_wxpusher(app_token: str, uids_raw: str, title: str, content: str) -> dict[str, Any]:
    uids = [u.strip() for u in re.split(r"[,;\s]+", uids_raw.strip()) if u.strip()]
    if not uids:
        raise RuntimeError("WXPUSHER_UID is empty.")
    resp = http_post_json(
        "https://wxpusher.zjiecode.com/api/send/message",
        {
            "appToken": app_token.strip(),
            "summary": title[:99],
            "content": content,
            "contentType": 3,
            "uids": uids,
        },
    )
    if resp.get("code") != 1000:
        raise RuntimeError(f"WxPusher send failed: code={resp.get('code')} msg={resp.get('msg')}")
    return resp


def infer_smtp_host(user_email: str) -> str:
    domain = user_email.strip().split("@")[-1].lower() if "@" in user_email else ""
    known = {
        "qq.com": "smtp.qq.com",
        "foxmail.com": "smtp.qq.com",
        "163.com": "smtp.163.com",
        "126.com": "smtp.126.com",
        "gmail.com": "smtp.gmail.com",
        "outlook.com": "smtp-mail.outlook.com",
        "hotmail.com": "smtp-mail.outlook.com",
    }
    return known.get(domain, f"smtp.{domain}" if domain else "")


def _inline_md_to_html(text: str) -> str:
    escaped = html.escape(text)
    return re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", escaped)


def markdown_to_email_html(md_text: str) -> str:
    lines = md_text.splitlines()
    blocks: list[str] = []
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        if not line:
            i += 1
            continue
        if line.startswith("#### "):
            blocks.append(f"<h4 style='margin:14px 0 6px;color:#1f2937;'>{_inline_md_to_html(line[5:])}</h4>")
            i += 1
        elif line.startswith("### "):
            blocks.append(f"<h3 style='margin:0 0 10px;color:#111827;'>{_inline_md_to_html(line[4:])}</h3>")
            i += 1
        elif line.startswith("> "):
            blocks.append(
                f"<p style='margin:12px 0 0;padding:8px 10px;background:#f3f4f6;color:#4b5563;"
                f"font-size:12px;border-radius:6px;'>{_inline_md_to_html(line[2:])}</p>"
            )
            i += 1
        elif line.startswith("- "):
            items: list[str] = []
            while i < len(lines) and lines[i].strip().startswith("- "):
                items.append(f"<li style='margin:4px 0;'>{_inline_md_to_html(lines[i].strip()[2:])}</li>")
                i += 1
            blocks.append(f"<ul style='margin:4px 0 8px;padding-left:20px;'>{''.join(items)}</ul>")
        elif line.startswith("|"):
            table_lines: list[str] = []
            while i < len(lines) and lines[i].strip().startswith("|"):
                table_lines.append(lines[i].strip())
                i += 1
            rows: list[str] = []
            for row_idx, rline in enumerate(table_lines):
                cells = [c.strip() for c in rline.strip("|").split("|")]
                if row_idx == 1 and all(set(c) <= set("-: ") for c in cells):
                    continue
                tag = "th" if row_idx == 0 else "td"
                bg = "background:#f9fafb;font-weight:600;" if row_idx == 0 else ""
                row_html = "".join(
                    f"<{tag} style='border:1px solid #e5e7eb;padding:6px 8px;text-align:left;{bg}'>"
                    f"{_inline_md_to_html(c)}</{tag}>"
                    for c in cells
                )
                rows.append(f"<tr>{row_html}</tr>")
            blocks.append(
                f"<table style='border-collapse:collapse;width:100%;font-size:13px;margin:6px 0;'>{''.join(rows)}</table>"
            )
        else:
            blocks.append(f"<p style='margin:6px 0;'>{_inline_md_to_html(line)}</p>")
            i += 1

    body = "\n".join(blocks)
    return (
        "<!doctype html><html><body style='font-family:-apple-system,BlinkMacSystemFont,Segoe UI,PingFang SC,sans-serif;"
        f"color:#1f2937;line-height:1.6;max-width:640px;margin:0 auto;padding:12px;'>{body}</body></html>"
    )


def send_email_smtp(
    smtp_user: str,
    smtp_pass: str,
    title: str,
    content: str,
    smtp_host: str = "",
    smtp_port: int = 465,
    smtp_to: str = "",
) -> None:
    host = smtp_host.strip() or infer_smtp_host(smtp_user)
    if not host:
        raise RuntimeError("Missing SMTP_HOST (could not infer from SMTP_USER).")
    recipient = smtp_to.strip() or smtp_user.strip()

    msg = MIMEMultipart("alternative")
    msg["Subject"] = Header(title, "utf-8")
    msg["From"] = smtp_user.strip()
    msg["To"] = recipient
    msg.attach(MIMEText(content, "plain", "utf-8"))
    msg.attach(MIMEText(markdown_to_email_html(content), "html", "utf-8"))

    if smtp_port == 587:
        with smtplib.SMTP(host, smtp_port, timeout=HTTP_TIMEOUT) as server:
            server.starttls()
            server.login(smtp_user.strip(), smtp_pass.strip())
            server.sendmail(smtp_user.strip(), [recipient], msg.as_string())
    else:
        with smtplib.SMTP_SSL(host, smtp_port, timeout=HTTP_TIMEOUT) as server:
            server.login(smtp_user.strip(), smtp_pass.strip())
            server.sendmail(smtp_user.strip(), [recipient], msg.as_string())


def resolve_notify_channel(env: dict[str, str] | None = None) -> str:
    env_map = os.environ if env is None else env
    explicit = (env_map.get("NOTIFY_CHANNEL") or "").strip().lower()
    if explicit in ("wxpusher", "email", "pushplus"):
        return explicit
    if (env_map.get("WXPUSHER_APP_TOKEN") or "").strip() and (env_map.get("WXPUSHER_UID") or "").strip():
        return "wxpusher"
    if (env_map.get("SMTP_USER") or "").strip() and (env_map.get("SMTP_PASS") or "").strip():
        return "email"
    if (env_map.get("PUSHPLUS_TOKEN") or "").strip():
        return "pushplus"
    return "none"


def dispatch_notification(title: str, content: str, env: dict[str, str] | None = None) -> str:
    env_map = os.environ if env is None else env
    channel = resolve_notify_channel(env_map)
    if channel == "wxpusher":
        send_wxpusher(
            env_map.get("WXPUSHER_APP_TOKEN", ""),
            env_map.get("WXPUSHER_UID", ""),
            title,
            content,
        )
        return "wxpusher"
    if channel == "email":
        port_raw = (env_map.get("SMTP_PORT") or "465").strip()
        send_email_smtp(
            smtp_user=env_map.get("SMTP_USER", ""),
            smtp_pass=env_map.get("SMTP_PASS", ""),
            title=title,
            content=content,
            smtp_host=env_map.get("SMTP_HOST", ""),
            smtp_port=int(port_raw) if port_raw.isdigit() else 465,
            smtp_to=env_map.get("SMTP_TO", ""),
        )
        return "email"
    if channel == "pushplus":
        send_pushplus(env_map.get("PUSHPLUS_TOKEN", ""), title, content)
        return "pushplus"
    raise SystemExit(
        "No notification channel configured. Set WXPUSHER_APP_TOKEN+WXPUSHER_UID, "
        "SMTP_USER+SMTP_PASS, or PUSHPLUS_TOKEN (or pass --dry-run)."
    )


def load_config(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Daily weather decision briefing for PushPlus.")
    parser.add_argument("--config", default="config.json", help="Path to config.json")
    parser.add_argument("--mode", choices=["auto", "morning", "noon"], default="auto")
    parser.add_argument("--location", default="", help="Override active location key")
    parser.add_argument("--snapshot", default="state/morning_snapshot.json", help="Morning snapshot JSON path")
    parser.add_argument("--dry-run", action="store_true", help="Print briefing without calling PushPlus")
    parser.add_argument("--force-push", action="store_true", help="In noon mode, push even if no major change")
    parser.add_argument(
        "--mask-logs",
        action="store_true",
        help="Redact location name, coordinates, and message content from stdout/stderr (for public CI)",
    )
    args = parser.parse_args(argv)

    mask_logs = args.mask_logs or is_truthy(os.environ.get("MASK_LOGS"))

    cfg = load_config(Path(args.config))
    tz_name = str(cfg.get("timezone", "Asia/Shanghai"))
    now = get_local_now(tz_name)
    today_str = now.strftime("%Y-%m-%d")

    mode = args.mode
    if mode == "auto":
        mode = "morning" if now.hour < 11 else "noon"

    loc_key, loc_cfg = resolve_location(cfg, cli_location=args.location)
    thresholds = cfg.get("thresholds") or {}

    qweather_host = os.environ.get("QWEATHER_API_HOST", "").strip() or None
    qweather_project_id = os.environ.get("QWEATHER_PROJECT_ID", "").strip() or None
    qweather_key_id = os.environ.get("QWEATHER_KEY_ID", "").strip() or None
    qweather_private_key = os.environ.get("QWEATHER_PRIVATE_KEY", "").strip() or None
    qweather_api_key = os.environ.get("QWEATHER_API_KEY", "").strip() or None

    bundle = build_weather_bundle(
        location_key=loc_key,
        loc_cfg=loc_cfg,
        tz_name=tz_name,
        target_date=today_str,
        qweather_host=qweather_host,
        qweather_project_id=qweather_project_id,
        qweather_key_id=qweather_key_id,
        qweather_private_key=qweather_private_key,
        qweather_api_key=qweather_api_key,
        mask_logs=mask_logs,
    )

    snapshot_path = Path(args.snapshot)
    change_count = 0

    if mode == "morning":
        title, content = render_morning_brief(bundle, thresholds)
        snap = build_snapshot(bundle, thresholds)
        snapshot_path.parent.mkdir(parents=True, exist_ok=True)
        snapshot_path.write_text(json.dumps(snap, ensure_ascii=False, indent=2), encoding="utf-8")
        if not mask_logs:
            print(f"[info] Saved morning snapshot to {snapshot_path}")
    else:
        morning_snap: dict[str, Any] | None = None
        if snapshot_path.exists():
            try:
                morning_snap = json.loads(snapshot_path.read_text(encoding="utf-8"))
            except Exception as exc:
                print(
                    f"[warn] Failed to read morning snapshot: {sanitize_log_text(str(exc), mask_logs)}",
                    file=sys.stderr,
                )
        should_push, reasons, _ = compare_noon_snapshot(morning_snap, bundle, thresholds)
        change_count = len(reasons)
        if not should_push and not args.force_push:
            if mask_logs:
                print(
                    f"[info] date={today_str} mode=noon source={bundle.source_code} "
                    f"auth={bundle.qweather_auth} push=skipped reason=no_significant_change"
                )
            else:
                print(f"[info] 午间复核完成（{today_str} {bundle.location_name}）：下午预报无显著变盘，跳过推送。")
            return 0
        if not reasons:
            reasons = ["手动强制测试推送（下午预报相比早报无显著变盘）"]
        title, content = render_noon_alert(bundle, reasons, thresholds)

    if args.dry_run:
        if mask_logs:
            print(
                f"[info] date={today_str} mode={mode} source={bundle.source_code} "
                f"auth={bundle.qweather_auth} push=dry_run (content masked)"
            )
            return 0
        print(f"=== DRY RUN TITLE ===\n{title}\n")
        print(f"=== DRY RUN CONTENT ===\n{content}")
        return 0

    sent_channel = dispatch_notification(title, content)
    if mask_logs:
        extra = f" changes={change_count}" if mode == "noon" else ""
        print(
            f"[info] date={today_str} mode={mode} source={bundle.source_code} "
            f"auth={bundle.qweather_auth} channel={sent_channel} push=sent{extra}"
        )
    else:
        print(f"[info] Notification sent via {sent_channel} ({mode}): {title}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
