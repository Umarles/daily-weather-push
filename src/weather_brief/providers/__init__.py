"""Weather data provider fusion (QWeather primary + Open-Meteo backfill/fallback)."""

from __future__ import annotations

import sys
from typing import Any

from weather_brief.models import HourlyPoint, WarningItem, WeatherBundle
from weather_brief.providers.open_meteo import fetch_open_meteo
from weather_brief.providers.qweather import fetch_qweather_overlay, resolve_qweather_auth
from weather_brief.utils import aqi_category, classify_network_error, compute_location_hash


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
    qweather_developer_id: str | None = None,
    mask_logs: bool = False,
) -> WeatherBundle:
    lat = float(loc_cfg["lat"])
    lon = float(loc_cfg["lon"])
    name = str(loc_cfg["name"])
    loc_hash = compute_location_hash(location_key, lat, lon)
    has_qweather = bool(
        qweather_host and ((qweather_project_id and qweather_key_id and qweather_private_key) or qweather_api_key)
    )

    om_points: dict[int, HourlyPoint] = {}
    yesterday_points: dict[int, HourlyPoint] = {}
    tomorrow_points: dict[int, HourlyPoint] = {}
    sunrise: str | None = None
    sunset: str | None = None
    open_meteo_exc: Exception | None = None

    try:
        om_points, yesterday_points, tomorrow_points, sunrise, sunset = fetch_open_meteo(
            lat, lon, tz_name, target_date, mask_logs=mask_logs
        )
        if not om_points:
            raise RuntimeError(f"Open-Meteo returned no hourly data for {target_date}")
    except Exception as exc:
        open_meteo_exc = exc
        if not has_qweather:
            raise
        if mask_logs:
            reason = classify_network_error(exc)
            suffix = f" reason={reason}" if reason != "other" else ""
            print(
                f"[warn] source=open-meteo stage=forecast fallback=qweather error={type(exc).__name__}{suffix}",
                file=sys.stderr,
            )
        else:
            print(f"[warn] Open-Meteo failed, falling back to QWeather: {exc}", file=sys.stderr)

    warnings: list[WarningItem] = []
    qweather_used = False
    qweather_error: str | None = None
    qweather_auth = "none"
    current_aqi: int | None = None
    current_aqi_cat: str | None = None

    if has_qweather:
        try:
            qweather_auth, auth_headers = resolve_qweather_auth(
                qweather_host,
                qweather_project_id,
                qweather_key_id,
                qweather_private_key,
                qweather_api_key,
                developer_id=qweather_developer_id,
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
                if om_points:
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
                        if "humidity" in patch:
                            pt.humidity = patch["humidity"]
                else:
                    for hour, patch in sorted(qw_overlay.items()):
                        temp = float(patch.get("temp", 0.0))
                        wind_speed = float(patch.get("wind_speed", 0.0))
                        wind_gust = float(patch.get("wind_gust", wind_speed))
                        om_points[hour] = HourlyPoint(
                            hour=hour,
                            date_str=target_date,
                            temp=round(temp, 1),
                            feels_like=round(temp, 1),
                            weather_text=str(patch.get("weather_text") or "多云"),
                            wind_speed=round(wind_speed, 1),
                            wind_gust=round(max(wind_gust, wind_speed), 1),
                            uv_index=0.0,
                            rain_prob=int(patch.get("rain_prob", 0)),
                            rain_mm=round(float(patch.get("rain_mm", 0.0)), 2),
                            humidity=patch.get("humidity"),
                            pm25=None,
                            cn_aqi=current_aqi,
                        )
        except Exception as exc:
            if mask_logs:
                qweather_error = type(exc).__name__
                reason = classify_network_error(exc)
                suffix = f" reason={reason}" if reason != "other" else ""
                print(
                    f"[warn] source=qweather stage=overlay fallback=open-meteo error={qweather_error}{suffix}",
                    file=sys.stderr,
                )
            else:
                qweather_error = str(exc)
                print(f"[warn] QWeather failed, falling back to Open-Meteo: {qweather_error}", file=sys.stderr)

    if not om_points:
        if open_meteo_exc is not None:
            raise open_meteo_exc
        raise RuntimeError(f"No weather hourly data available for {target_date}")

    ordered = [om_points[h] for h in sorted(om_points.keys())]
    yesterday_ordered = [yesterday_points[h] for h in sorted(yesterday_points.keys())]
    tomorrow_ordered = [tomorrow_points[h] for h in sorted(tomorrow_points.keys())]
    if current_aqi is None:
        aqi_samples = [p.cn_aqi for p in ordered if 8 <= p.hour <= 22 and p.cn_aqi is not None]
        if aqi_samples:
            current_aqi = round(sum(aqi_samples) / len(aqi_samples))
            current_aqi_cat = aqi_category(current_aqi)

    if qweather_used and open_meteo_exc is not None:
        auth_tag = "JWT" if qweather_auth == "jwt" else "API Key"
        source_label = f"和风({auth_tag}·兜底/缺UV)"
        source_code = "qweather-fallback"
    elif qweather_used:
        auth_tag = "JWT" if qweather_auth == "jwt" else "API Key"
        source_label = f"和风({auth_tag})+Open-Meteo"
        source_code = "qweather+open-meteo"
    elif qweather_error:
        source_label = "Open-Meteo(兜底)"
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
        yesterday_hourly=yesterday_ordered,
        tomorrow_hourly=tomorrow_ordered,
        sunrise=sunrise,
        sunset=sunset,
        warnings=warnings,
        current_aqi=current_aqi,
        current_aqi_category=current_aqi_cat,
        source_label=source_label,
        source_code=source_code,
        qweather_auth=qweather_auth,
        qweather_used=qweather_used,
        qweather_error=qweather_error,
    )
