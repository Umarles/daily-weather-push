"""Open-Meteo forecast (yesterday/today/tomorrow + humidity + sunset) and CAMS UV/PM2.5 provider."""

from __future__ import annotations

import urllib.parse
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

from weather_brief.models import HourlyPoint
from weather_brief.utils import clamp_percent, http_get_json, log_provider_warning, pm25_to_cn_aqi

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


def adjust_uv_for_clouds(uv: float, clear_uv: float | None, cloud_cover: float | None) -> float:
    """Apply conservative cloud attenuation when coarse UV model misses heavy local cloud cover."""
    val = max(0.0, float(uv))
    if val <= 0.0 or cloud_cover is None or cloud_cover <= 50.0:
        return round(val, 1)
    if clear_uv is not None and clear_uv > 0.0 and (clear_uv - val) >= 0.15:
        return round(val, 1)
    frac = min(100.0, max(0.0, float(cloud_cover))) / 100.0
    factor = 1.0 - 0.55 * (frac * frac)
    return round(val * factor, 1)


def _at_opt_float(seq: Sequence[Any], idx: int) -> float | None:
    return float(seq[idx]) if idx < len(seq) and seq[idx] is not None else None


def _at_float(seq: Sequence[Any], idx: int, default: float) -> float:
    return float(seq[idx]) if idx < len(seq) and seq[idx] is not None else default


def _at_int(seq: Sequence[Any], idx: int, default: int, *, round_val: bool = True) -> int:
    if idx >= len(seq) or seq[idx] is None:
        return default
    return int(round(seq[idx])) if round_val else int(seq[idx])


def _extract_sun_times(daily_data: dict[str, Any], target_date: str) -> tuple[str | None, str | None]:
    daily_times = daily_data.get("time") or []
    sunrises = daily_data.get("sunrise") or []
    sunsets = daily_data.get("sunset") or []
    for idx, d_str in enumerate(daily_times):
        if d_str == target_date:
            sunrise = str(sunrises[idx])[11:16] if idx < len(sunrises) and sunrises[idx] else None
            sunset = str(sunsets[idx])[11:16] if idx < len(sunsets) and sunsets[idx] else None
            return sunrise, sunset
    return None, None


def _fetch_open_meteo_air_quality(
    lat: float,
    lon: float,
    tz_name: str,
    mask_logs: bool,
) -> tuple[dict[str, float], dict[str, float], dict[str, float]]:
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
            if (pm := _at_opt_float(aq_pm, idx)) is not None:
                pm25_by_time[t_str] = pm
            if (uv_val := _at_opt_float(aq_uv, idx)) is not None:
                cams_uv_by_time[t_str] = uv_val
            if (clear_val := _at_opt_float(aq_clear, idx)) is not None:
                cams_clear_uv_by_time[t_str] = clear_val
    except Exception as exc:
        log_provider_warning(
            "open-meteo",
            "air_quality",
            exc,
            mask_logs=mask_logs,
            plain_prefix="Open-Meteo air quality fetch failed",
        )
    return pm25_by_time, cams_uv_by_time, cams_clear_uv_by_time


def fetch_open_meteo(
    lat: float,
    lon: float,
    tz_name: str,
    target_date: str,
    mask_logs: bool = False,
) -> tuple[dict[int, HourlyPoint], dict[int, HourlyPoint], dict[int, HourlyPoint], str | None, str | None]:
    target_dt = datetime.strptime(target_date, "%Y-%m-%d")
    yesterday_date = (target_dt - timedelta(days=1)).strftime("%Y-%m-%d")
    tomorrow_date = (target_dt + timedelta(days=1)).strftime("%Y-%m-%d")

    forecast_params = urllib.parse.urlencode(
        {
            "latitude": f"{lat:.4f}",
            "longitude": f"{lon:.4f}",
            "hourly": ",".join(
                [
                    "temperature_2m",
                    "apparent_temperature",
                    "relative_humidity_2m",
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
            "daily": "sunrise,sunset",
            "wind_speed_unit": "kmh",
            "timezone": tz_name,
            "past_days": 1,
            "forecast_days": 2,
        }
    )
    forecast_url = f"https://api.open-meteo.com/v1/forecast?{forecast_params}"
    data = http_get_json(forecast_url)
    hourly_data = data.get("hourly") or {}
    times = hourly_data.get("time") or []

    sunrise, sunset = _extract_sun_times(data.get("daily") or {}, target_date)
    pm25_by_time, cams_uv_by_time, cams_clear_uv_by_time = _fetch_open_meteo_air_quality(
        lat, lon, tz_name, mask_logs
    )

    today_points: dict[int, HourlyPoint] = {}
    yesterday_points: dict[int, HourlyPoint] = {}
    tomorrow_points: dict[int, HourlyPoint] = {}
    buckets = {
        target_date: today_points,
        yesterday_date: yesterday_points,
        tomorrow_date: tomorrow_points,
    }

    temps = hourly_data.get("temperature_2m") or []
    feels = hourly_data.get("apparent_temperature") or []
    hums = hourly_data.get("relative_humidity_2m") or []
    probs = hourly_data.get("precipitation_probability") or []
    precips = hourly_data.get("precipitation") or []
    codes = hourly_data.get("weather_code") or []
    clouds = hourly_data.get("cloud_cover") or []
    speeds = hourly_data.get("wind_speed_10m") or []
    gusts = hourly_data.get("wind_gusts_10m") or []
    uvs = hourly_data.get("uv_index") or []
    clear_uvs = hourly_data.get("uv_index_clear_sky") or []

    for idx, t_str in enumerate(times):
        day_key = t_str[:10]
        if day_key not in buckets:
            continue
        hour = int(t_str[11:13])
        temp = _at_float(temps, idx, 0.0)
        feel = _at_float(feels, idx, temp)
        hum = int(round(hums[idx])) if idx < len(hums) and hums[idx] is not None else None
        prob = _at_int(probs, idx, 0)
        rain_mm = _at_float(precips, idx, 0.0)
        code = _at_int(codes, idx, 0, round_val=False)
        cloud = _at_opt_float(clouds, idx)
        speed = _at_float(speeds, idx, 0.0)
        gust = _at_float(gusts, idx, speed)
        if t_str in cams_uv_by_time:
            raw_uv = cams_uv_by_time[t_str]
            raw_clear = cams_clear_uv_by_time.get(t_str)
        else:
            raw_uv = _at_float(uvs, idx, 0.0)
            raw_clear = _at_opt_float(clear_uvs, idx)
        uv = adjust_uv_for_clouds(raw_uv, raw_clear, cloud)
        pm25 = pm25_by_time.get(t_str)
        buckets[day_key][hour] = HourlyPoint(
            hour=hour,
            date_str=day_key,
            temp=round(temp, 1),
            feels_like=round(feel, 1),
            weather_text=WMO_CODE_MAP.get(code, "多云"),
            wind_speed=round(speed, 1),
            wind_gust=round(max(gust, speed), 1),
            uv_index=uv,
            rain_prob=clamp_percent(prob),
            rain_mm=round(max(rain_mm, 0.0), 2),
            humidity=clamp_percent(hum) if hum is not None else None,
            pm25=round(pm25, 1) if pm25 is not None else None,
            cn_aqi=pm25_to_cn_aqi(pm25),
        )
    return today_points, yesterday_points, tomorrow_points, sunrise, sunset
