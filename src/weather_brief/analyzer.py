"""Meteorological decision engine: rain intensity, wind, UV, humidity/drying/moisturizing, running, and diffs."""

from __future__ import annotations

import hashlib
from collections import Counter
from typing import Any

from weather_brief.models import HourlyPoint, WarningItem, WeatherBundle
from weather_brief.utils import aqi_category, beaufort_level, compute_dew_point, fmt_int, format_hour_ranges


def select_hours(hourly: list[HourlyPoint], start_h: int, end_h: int) -> list[HourlyPoint]:
    return [p for p in hourly if start_h <= p.hour <= end_h]


def is_rainy_point(pt: HourlyPoint, rain_prob_min: int, rain_mm_min: float) -> bool:
    return pt.rain_prob >= rain_prob_min or pt.rain_mm >= rain_mm_min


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
            "max_rain_mm_hr": 0.0,
            "max_rain_hour": 0,
            "avg_humidity": None,
            "min_humidity": None,
            "max_humidity": None,
            "avg_dew_point": None,
            "min_dew_point": None,
            "max_aqi": None,
            "main_weather": "-",
        }
    max_gust_pt = max(points, key=lambda p: p.wind_gust)
    max_uv_pt = max(points, key=lambda p: p.uv_index)
    max_rain_pt = max(points, key=lambda p: (p.rain_mm, p.rain_prob))
    aqis = [p.cn_aqi for p in points if p.cn_aqi is not None]
    hums = [p.humidity for p in points if p.humidity is not None]
    dew_pts = [compute_dew_point(p.temp, p.humidity) for p in points if p.humidity is not None]

    rainy_texts = [p.weather_text for p in points if any(k in p.weather_text for k in ("雨", "雪", "雷", "雹"))]
    candidates = rainy_texts or [p.weather_text for p in points]
    main_weather = Counter(candidates).most_common(1)[0][0]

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
        "max_rain_mm_hr": round(max_rain_pt.rain_mm, 2),
        "max_rain_hour": max_rain_pt.hour,
        "avg_humidity": round(sum(hums) / len(hums)) if hums else None,
        "min_humidity": min(hums) if hums else None,
        "max_humidity": max(hums) if hums else None,
        "avg_dew_point": round(sum(dew_pts) / len(dew_pts), 1) if dew_pts else None,
        "min_dew_point": round(min(dew_pts), 1) if dew_pts else None,
        "max_aqi": max(aqis) if aqis else None,
        "main_weather": main_weather,
    }


def classify_rain_intensity(max_mm_hr: float, total_mm: float) -> tuple[str, bool]:
    """Return (Chinese rain intensity label, whether to warn against mesh/light shoes)."""
    if max_mm_hr >= 8.0 or total_mm >= 15.0:
        return "大雨", True
    if max_mm_hr >= 2.5 or total_mm >= 5.0:
        return "中雨", True
    if max_mm_hr >= 0.5 or total_mm >= 1.5:
        return "小雨", False
    return "零星小雨", False


def evaluate_humidity_tips(
    sm: dict[str, Any],
    has_rain: bool,
) -> tuple[str | None, list[str]]:
    """Return (clothing comfort tag like '湿冷'/'闷热', concise footer tags for outdoor drying)."""
    avg_hum = sm.get("avg_humidity")
    if avg_hum is None:
        return None, []

    min_feels = float(sm["min_feels"])
    max_feels = float(sm["max_feels"])

    comfort_tag: str | None = None
    if min_feels <= 8.0 and max_feels <= 14.0 and avg_hum >= 75:
        comfort_tag = "湿冷注意防风保暖"
    elif max_feels >= 28.0 and avg_hum >= 70:
        comfort_tag = "闷热注意透气"

    tips: list[str] = []
    if has_rain or avg_hum >= 80:
        tips.append("不宜室外晾晒")
    elif avg_hum <= 65:
        tips.append("宜晾晒")

    return comfort_tag, tips


def evaluate_moisturizing(
    sm: dict[str, Any],
    thresholds: dict[str, Any] | None = None,
) -> str:
    """Return a 4-tier daily moisturizing intensity recommendation based on dew point, RH, cold, and wind."""
    avg_hum = sm.get("avg_humidity")
    min_hum = sm.get("min_humidity")
    avg_dp = sm.get("avg_dew_point")
    if avg_hum is None or avg_dp is None:
        return "湿度数据缺失，按日常习惯保湿"

    cfg = thresholds or {}
    gust_warn = float(cfg.get("gust_umbrella_warn", 29))
    min_feels = float(sm["min_feels"])
    max_feels = float(sm["max_feels"])
    max_gust = float(sm["max_gust"])
    windy = max_gust >= gust_warn
    wind_tag = f"{beaufort_level(max_gust)}级风" if windy else ""

    is_heavy = (
        avg_dp <= -5.0
        or avg_hum <= 30
        or (min_hum is not None and min_hum <= 22)
        or (
            (avg_dp <= 0.0 or avg_hum <= 40 or (min_hum is not None and min_hum <= 32))
            and (windy or min_feels <= 2.0)
        )
    )
    if is_heavy:
        if avg_hum <= 35 or (min_hum is not None and min_hum <= 25):
            cause = "干冷" if max_feels <= 15 else "空气很干"
        else:
            cause = "低温低露点"
        cause_full = f"{cause}+{wind_tag}" if wind_tag else cause
        return f"**重点保湿**（{cause_full}，建议厚涂乳液或叠加面霜+护唇）"

    is_enhanced = (
        avg_dp <= 4.0
        or avg_hum <= 45
        or (min_hum is not None and min_hum <= 35)
        or (avg_hum <= 55 and (windy or max_feels <= 15.0))
    )
    if is_enhanced:
        if avg_hum <= 45 or (min_hum is not None and min_hum <= 35):
            cause = "空气偏干" if avg_hum <= 45 else "午后偏干"
        elif avg_dp <= 4.0:
            cause = "低温含水量低"
        else:
            cause = "微干偏凉"
        cause_full = f"{cause}+{wind_tag}" if wind_tag else cause
        return f"**加强保湿**（{cause_full}，建议偏厚涂乳液，留意两颊与唇周）"

    is_light = avg_dp >= 18.0 or (avg_hum >= 72 and max_feels >= 24.0)
    if is_light:
        cause = "湿热易出油" if max_feels >= 27.0 else "空气湿润"
        return f"**清爽保湿**（{cause}，建议薄涂轻薄乳液/凝露，减少黏腻）"

    if min_hum is not None and min_hum <= 40:
        return "**常规保湿**（整体适中、午后略干，正常涂乳液即可）"
    return "**常规保湿**（温湿度适中，正常薄涂乳液即可）"


def clothing_advice(min_feels: float, max_feels: float, swing_warn: float) -> str:
    swing = round(max_feels) - round(min_feels)
    # Large diurnal swing: choose outer layer by morning cold + mention afternoon peel-off
    if min_feels <= 10 and max_feels >= 22:
        return f"早晚厚外套/卫衣，午后可脱至短袖（温差{swing}℃宜叠穿）"
    if min_feels <= 5 and max_feels >= 15:
        return f"早晚轻羽绒/厚外套，午后单穿卫衣（温差{swing}℃宜叠穿）"
    if swing >= swing_warn and min_feels <= 8:
        outer = "轻羽绒/厚外套" if min_feels <= 5 else "厚外套/防风夹克"
        inner = "内搭长袖/卫衣" if max_feels <= 18 else "内搭薄长袖/短袖"
        return f"早晚{outer}，午后{inner}（温差{swing}℃宜叠穿）"

    if max_feels <= 5:
        base = "羽绒服/厚棉服"
    elif max_feels <= 12:
        base = "厚外套/轻羽绒+卫衣"
    elif max_feels <= 18:
        base = "防风夹克/薄外套+长袖"
    elif max_feels <= 24:
        base = "长袖/薄卫衣+备薄外套"
    elif max_feels <= 29:
        base = "短袖为主"
    else:
        base = "透气短袖防暑"

    if swing >= swing_warn:
        return f"{base}（温差{swing}℃宜叠穿）"
    return base


def format_yesterday_delta(bundle: WeatherBundle, thresholds: dict[str, Any]) -> str | None:
    if not bundle.yesterday_hourly:
        return None
    day_start = int(thresholds.get("day_start_hour", 8))
    day_end = int(thresholds.get("day_end_hour", 23))
    today_pts = select_hours(bundle.hourly, day_start, day_end)
    yest_pts = select_hours(bundle.yesterday_hourly, day_start, day_end)
    if not today_pts or not yest_pts:
        return None
    today_avg = sum(p.feels_like for p in today_pts) / len(today_pts)
    yest_avg = sum(p.feels_like for p in yest_pts) / len(yest_pts)
    delta = round(today_avg - yest_avg)
    if delta <= -2:
        return f"比昨冷{abs(delta)}℃"
    if delta >= 2:
        return f"比昨暖{delta}℃"
    return None


def _fmt_aqi_range(values: list[int]) -> str:
    if not values:
        return "AQI未知"
    lo, hi = min(values), max(values)
    cat = aqi_category(hi)
    if lo == hi:
        return f"AQI {hi}{cat}"
    return f"AQI {lo}~{hi}{cat}"


def _fmt_uv_summary(values: list[float]) -> str:
    if not values:
        return "UV未知"
    hi = max(values)
    if hi < 0.1:
        return "UV 0"
    lo = min(values)
    if round(lo, 1) == round(hi, 1):
        return f"UV {hi:.1f}"
    return f"UV≤{hi:.1f}"


def evaluate_running(bundle: WeatherBundle, thresholds: dict[str, Any]) -> str:
    start_h = int(thresholds.get("run_start_hour", 17))
    end_h = int(thresholds.get("run_end_hour", 22))
    rain_prob_min = int(thresholds.get("rain_prob_min", 40))
    rain_mm_min = float(thresholds.get("rain_mm_min", 0.1))
    gust_warn = float(thresholds.get("gust_umbrella_warn", 29))
    uv_tan = float(thresholds.get("uv_tanning_min", 2.0))
    uv_sun = float(thresholds.get("uv_sunscreen_min", 3.0))
    aqi_good = int(thresholds.get("run_aqi_good", 100))
    aqi_bad = int(thresholds.get("run_aqi_bad", 150))

    run_pts = select_hours(bundle.hourly, start_h, end_h)
    if not run_pts:
        return "时段数据缺失"

    sunset_prefix = f"{bundle.sunset}日落，" if bundle.sunset else ""

    def _hour_aqi(pt: HourlyPoint) -> int | None:
        return pt.cn_aqi if pt.cn_aqi is not None else bundle.current_aqi

    def _is_rainy(pt: HourlyPoint) -> bool:
        return is_rainy_point(pt, rain_prob_min, rain_mm_min)

    ideal_pts: list[HourlyPoint] = []
    caution_pts: list[HourlyPoint] = []

    for pt in run_pts:
        if _is_rainy(pt):
            continue
        pt_aqi = _hour_aqi(pt)
        if pt_aqi is not None and pt_aqi > aqi_bad:
            continue
        is_caution = (
            (pt_aqi is not None and pt_aqi > aqi_good)
            or pt.uv_index >= uv_tan
            or pt.wind_gust >= gust_warn
        )
        if is_caution:
            caution_pts.append(pt)
        else:
            ideal_pts.append(pt)

    if ideal_pts:
        slot = format_hour_ranges([p.hour for p in ideal_pts], compact=True)
        aqis = [v for v in (_hour_aqi(p) for p in ideal_pts) if v is not None]
        uv_str = _fmt_uv_summary([p.uv_index for p in ideal_pts])
        return f"{sunset_prefix}**{slot}适宜**（{_fmt_aqi_range(aqis)}，{uv_str}）"

    if caution_pts:
        slot = format_hour_ranges([p.hour for p in caution_pts], compact=True)
        aqis = [v for v in (_hour_aqi(p) for p in caution_pts) if v is not None]
        max_uv = max(p.uv_index for p in caution_pts)
        max_gust = max(p.wind_gust for p in caution_pts)
        notes: list[str] = []
        if aqis and max(aqis) > aqi_good:
            notes.append(_fmt_aqi_range(aqis))
        if max_uv >= uv_sun:
            notes.append(f"UV {max_uv:.1f}需防晒")
        elif max_uv >= uv_tan:
            notes.append(f"UV {max_uv:.1f}防晒黑")
        if max_gust >= gust_warn:
            notes.append(f"风偏大({beaufort_level(max_gust)}级)")
        if aqis and max(aqis) <= aqi_good:
            notes.append(_fmt_aqi_range(aqis))
        if max_uv < uv_tan:
            notes.append(_fmt_uv_summary([p.uv_index for p in caution_pts]))
        return f"{sunset_prefix}**{slot}可跑**（注意：{'，'.join(notes)}）"

    rainy_pts = [p for p in run_pts if _is_rainy(p)]
    dry_pts = [p for p in run_pts if not _is_rainy(p)]
    reasons: list[str] = []
    if len(rainy_pts) == len(run_pts):
        reasons.append("全程有雨")
    else:
        if rainy_pts:
            reasons.append(f"{format_hour_ranges([p.hour for p in rainy_pts], compact=True)}有雨")
        bad_aqis = [v for v in (_hour_aqi(p) for p in dry_pts) if v is not None]
        if bad_aqis:
            reasons.append(_fmt_aqi_range(bad_aqis))
    return f"{sunset_prefix}**不建议**（{'，'.join(reasons)}）"


def evaluate_tomorrow_alert(bundle: WeatherBundle, thresholds: dict[str, Any]) -> str | None:
    if not bundle.tomorrow_hourly:
        return None
    day_start = int(thresholds.get("day_start_hour", 8))
    day_end = int(thresholds.get("day_end_hour", 23))
    today_pts = select_hours(bundle.hourly, day_start, day_end)
    tom_pts = select_hours(bundle.tomorrow_hourly, day_start, day_end)
    if not today_pts or not tom_pts:
        return None

    alert_cfg = thresholds.get("tomorrow_alert") or {}
    drop_min = float(alert_cfg.get("temp_drop_min", 5.0))
    rain_mm_min = float(alert_cfg.get("rain_mm_min", 5.0))
    gust_min = float(alert_cfg.get("gust_min", thresholds.get("gust_umbrella_warn", 29)))

    today_max_feels = round(max(p.feels_like for p in today_pts), 1)
    tom_sm = summarize_period(tom_pts)
    today_avg = sum(p.feels_like for p in today_pts) / len(today_pts)
    tom_avg = sum(p.feels_like for p in tom_pts) / len(tom_pts)
    eff_drop = max(today_avg - tom_avg, today_max_feels - tom_sm["max_feels"])

    items: list[str] = []
    if eff_drop >= drop_min:
        items.append(f"降温约{eff_drop:.0f}℃（体感{fmt_int(tom_sm['min_feels'])}~{fmt_int(tom_sm['max_feels'])}℃）")
    if tom_sm["total_rain_mm"] >= rain_mm_min or (
        tom_sm["max_rain_prob"] >= 60 and tom_sm["total_rain_mm"] >= 1.0
    ):
        rain_label, _ = classify_rain_intensity(tom_sm["max_rain_mm_hr"], tom_sm["total_rain_mm"])
        items.append(f"{rain_label}({tom_sm['max_rain_prob']}%/{tom_sm['total_rain_mm']:.1f}mm)")
    if tom_sm["max_gust"] >= gust_min:
        items.append(f"大风({beaufort_level(tom_sm['max_gust'])}级)")

    if not items:
        return None
    return "，".join(items)


def _hash_warning_key(w: WarningItem) -> str:
    return hashlib.sha256((w.id or w.title).encode()).hexdigest()[:12]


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
    rain_prob_jump = int(diff_cfg.get("rain_prob_jump", 15))
    rain_prob_cross = int(diff_cfg.get("rain_prob_cross", 40))
    rain_mm_new = float(diff_cfg.get("rain_mm_new", 0.5))
    rain_mm_escalate_min = float(diff_cfg.get("rain_mm_escalate_min", 5.0))
    rain_mm_escalate_delta = float(diff_cfg.get("rain_mm_escalate_delta", 4.0))
    gust_cross = float(diff_cfg.get("gust_cross", 29))
    gust_jump = float(diff_cfg.get("gust_jump", 10))
    uv_cross = float(diff_cfg.get("uv_cross", 3.0))
    feels_drop = float(diff_cfg.get("feels_drop", 4.0))

    now_snap = build_snapshot(current_bundle, thresholds)
    aft_now = now_snap["afternoon"]
    reasons: list[str] = []

    if (
        morning_snap is not None
        and morning_snap.get("date") == current_bundle.date_str
        and morning_snap.get("location_hash") == current_bundle.location_hash
    ):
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
        rain_escalated = (
            aft_now["total_rain_mm"] >= rain_mm_escalate_min
            and (aft_now["total_rain_mm"] - old_rain_mm) >= rain_mm_escalate_delta
        )
        if rain_crossed or rain_mm_appeared:
            reasons.append(
                f"☔ **降雨风险上升**：{old_rain_prob}% → **{aft_now['max_rain_prob']}%**"
                f"（{old_rain_mm:.1f} → **{aft_now['total_rain_mm']:.1f}mm**）"
            )
        elif rain_escalated:
            reasons.append(
                f"☔ **降雨明显加重**：{old_rain_mm:.1f} → **{aft_now['total_rain_mm']:.1f}mm**"
                f"（概率 **{aft_now['max_rain_prob']}%**）"
            )

        gust_crossed = old_gust < gust_cross and aft_now["max_gust"] >= gust_cross
        gust_spiked = (aft_now["max_gust"] - old_gust) >= gust_jump and aft_now["max_gust"] >= 24
        if gust_crossed or gust_spiked:
            lv = beaufort_level(aft_now["max_gust"])
            umb_hint = "，不建议打伞" if aft_now["max_gust"] >= gust_cross else ""
            reasons.append(f"💨 **风力明显增强**：达 **{lv}级**（@{aft_now['max_gust_hour']}点{umb_hint}）")

        if old_uv < uv_cross and aft_now["max_uv"] >= uv_cross:
            reasons.append(
                f"☀️ **UV 跨防晒线**：{old_uv:.1f} → **{aft_now['max_uv']:.1f}**（@{aft_now['max_uv_hour']}点），建议补涂"
            )

        drop = old_min_feels - aft_now["min_feels"]
        if drop >= feels_drop:
            reasons.append(
                f"🧥 **体感转冷**：最低体感 {fmt_int(old_min_feels)} → **{fmt_int(aft_now['min_feels'])}℃**（降{drop:.1f}℃）"
            )

        new_warns = [w for w in current_bundle.warnings if _hash_warning_key(w) not in old_warn_hashes]
        for w in new_warns:
            reasons.append(f"⚠️ **新增预警**：{w.title}")
    else:
        # Missing morning baseline: only alert on clear afternoon hazards to avoid false "change" noise
        if aft_now["total_rain_mm"] >= 1.5 or (
            aft_now["max_rain_prob"] >= 60 and aft_now["total_rain_mm"] >= rain_mm_new
        ):
            reasons.append(
                f"☔ **下午有明显降雨**：概率 **{aft_now['max_rain_prob']}%**，预计 **{aft_now['total_rain_mm']:.1f}mm**"
            )
        if aft_now["max_gust"] >= gust_cross:
            reasons.append(
                f"💨 **下午风偏大**：达 **{beaufort_level(aft_now['max_gust'])}级**（@{aft_now['max_gust_hour']}点，不建议打伞）"
            )
        for w in current_bundle.warnings:
            reasons.append(f"⚠️ **预警生效**：{w.title}")

    return bool(reasons), reasons, now_snap
