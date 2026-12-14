"""Compact, mobile-first Markdown and HTML renderers."""

from __future__ import annotations

import html
import re
from typing import Any

from weather_brief.analyzer import (
    classify_rain_intensity,
    clothing_advice,
    evaluate_humidity_tips,
    evaluate_moisturizing,
    evaluate_running,
    evaluate_tomorrow_alert,
    format_yesterday_delta,
    is_rainy_point,
    select_hours,
    summarize_period,
)
from weather_brief.config import DEFAULT_FEATURES
from weather_brief.models import HourlyPoint, WeatherBundle
from weather_brief.utils import aqi_category, beaufort_level, fmt_int, format_hour_ranges


def render_period_table(bundle: WeatherBundle, segments: list[tuple[str, int, int]]) -> str:
    """Render an ultra-compact 3-column table designed for narrow mobile screens."""
    lines = [
        "| 时段 | 温/体感 | UV/雨 |",
        "| :--- | :--- | :--- |",
    ]
    for label, s_h, e_h in segments:
        pts = select_hours(bundle.hourly, s_h, e_h)
        if not pts:
            continue
        sm = summarize_period(pts)
        temp_str = (
            f"{fmt_int(sm['min_temp'])}~{fmt_int(sm['max_temp'])}/"
            f"{fmt_int(sm['min_feels'])}~{fmt_int(sm['max_feels'])}℃"
        )
        if sm["max_uv"] < 0.1:
            uv_str = "0"
        elif sm["max_uv"] - sm["min_uv"] >= 1.0:
            uv_str = f"{sm['min_uv']:.1f}~{sm['max_uv']:.1f}"
        else:
            uv_str = f"{sm['max_uv']:.1f}"
        rain_str = f"{sm['max_rain_prob']}%" + (
            f"·{sm['total_rain_mm']:.1f}mm" if sm["total_rain_mm"] >= 0.1 else ""
        )
        lines.append(f"| {label} | {temp_str} | {uv_str} / {rain_str} |")
    return "\n".join(lines)


def _format_rain_and_wind(
    rain_pts: list[HourlyPoint],
    sm: dict[str, Any],
    rain_mm_min: float,
    gust_warn: float,
    gust_severe: float,
) -> tuple[str, str]:
    all_lv = beaufort_level(sm["max_gust"])
    if rain_pts:
        rain_range = format_hour_ranges([p.hour for p in rain_pts], compact=True)
        has_snow = any(any(k in p.weather_text for k in ("雪", "冻雨", "冰雹")) for p in rain_pts)
        rain_gust = max(p.wind_gust for p in rain_pts)
        gust_lv = beaufort_level(rain_gust)

        if has_snow:
            umbrella_line = (
                f"**带伞** {rain_range}降雪/雨夹雪({sm['max_rain_prob']}%/{sm['total_rain_mm']:.1f}mm，防滑保暖)"
            )
            title_rain = "带伞(雪)"
        elif sm["total_rain_mm"] < rain_mm_min:
            umbrella_line = f"**备伞** {rain_range}可能有雨({sm['max_rain_prob']}%)"
            title_rain = "备伞"
        else:
            rain_label, shoe_warn = classify_rain_intensity(sm["max_rain_mm_hr"], sm["total_rain_mm"])
            shoe_note = "，慎穿网面鞋" if shoe_warn else ""
            umbrella_line = (
                f"**带伞** {rain_range}{rain_label}({sm['max_rain_prob']}%/{sm['total_rain_mm']:.1f}mm{shoe_note})"
            )
            title_rain = f"带伞({rain_label})"

        if rain_gust >= gust_severe:
            wind_note = f"，⚠️降雨时段{gust_lv}级大风难打伞"
        elif rain_gust >= gust_warn:
            wind_note = f"，降雨时段风偏大({gust_lv}级)慎撑伞"
            if sm["max_gust"] >= gust_severe:
                wind_note += f"，另@{sm['max_gust_hour']}点达{all_lv}级大风"
        elif sm["max_gust"] >= gust_severe:
            wind_note = f"，⚠️全天另有{all_lv}级大风(@{sm['max_gust_hour']}点)注意防风"
        elif sm["max_gust"] >= gust_warn:
            wind_note = f"，另有{all_lv}级大风(@{sm['max_gust_hour']}点)注意防风"
        else:
            wind_note = ""
        return title_rain, umbrella_line + wind_note

    if sm["max_gust"] >= gust_severe:
        wind_note = f"，⚠️全天有{all_lv}级大风注意防风"
    elif sm["max_gust"] >= gust_warn:
        wind_note = f"，风偏大({all_lv}级)注意防风"
    else:
        wind_note = "，风温和"
    return "无雨", "无需带伞" + wind_note


def _format_uv_advice(
    day_pts: list[HourlyPoint],
    sm: dict[str, Any],
    uv_min: float,
    uv_tan_min: float,
    gust_warn: float,
    gust_severe: float,
) -> tuple[str, str]:
    uv_pts = [p for p in day_pts if p.uv_index >= uv_min]
    uv_mild_pts = [p for p in day_pts if uv_tan_min <= p.uv_index < uv_min] if uv_tan_min < uv_min else []

    if uv_pts:
        uv_range = format_hour_ranges([p.hour for p in uv_pts], compact=True)
        uv_max_gust = max(p.wind_gust for p in uv_pts)
        if uv_max_gust >= gust_severe:
            sun_umbrella_advice = "风太大不建议打伞，改涂防晒/戴帽"
        elif uv_max_gust >= gust_warn:
            sun_umbrella_advice = "风偏大不建议打伞防晒，改涂防晒"
        else:
            sun_umbrella_advice = "**可打伞防晒**"
        uv_full = f"**需防晒** {uv_range}（峰值**{sm['max_uv']:.1f}**@{sm['max_uv_hour']}点），{sun_umbrella_advice}"
        if uv_mild_pts:
            mild_range = format_hour_ranges([p.hour for p in uv_mild_pts], compact=True)
            mild_max_gust = max(p.wind_gust for p in uv_mild_pts)
            mild_action = "建议涂防晒" if mild_max_gust >= gust_warn else "可打伞/涂防晒"
            uv_full += f"；另{mild_range}防晒黑{mild_action}"
        return f"防晒(UV{sm['max_uv']:.0f})", uv_full

    if uv_mild_pts:
        mild_range = format_hour_ranges([p.hour for p in uv_mild_pts], compact=True)
        mild_max_gust = max(p.wind_gust for p in uv_mild_pts)
        if mild_max_gust >= gust_severe:
            mild_action = "风太大难打伞，防晒黑建议涂防晒/戴帽"
        elif mild_max_gust >= gust_warn:
            mild_action = "风偏大难打伞，防晒黑建议涂防晒"
        else:
            mild_action = "户外久待防晒黑**可打伞**/涂防晒"
        return "轻防晒", f"防晒伤免涂（峰值**{sm['max_uv']:.1f}**@{sm['max_uv_hour']}点），{mild_range}{mild_action}"

    return "免防晒", f"无需防晒（最高{sm['max_uv']:.1f}）"


def render_morning_brief(
    bundle: WeatherBundle,
    thresholds: dict[str, Any],
    features: dict[str, bool] | None = None,
) -> tuple[str, str]:
    feat = {**DEFAULT_FEATURES, **(features or {})}

    day_start = int(thresholds.get("day_start_hour", 8))
    day_end = int(thresholds.get("day_end_hour", 23))
    rain_prob_min = int(thresholds.get("rain_prob_min", 40))
    rain_mm_min = float(thresholds.get("rain_mm_min", 0.1))
    gust_warn = float(thresholds.get("gust_umbrella_warn", 29))
    gust_severe = float(thresholds.get("gust_severe", 39))
    uv_min = float(thresholds.get("uv_sunscreen_min", 3.0))
    uv_tan_min = float(thresholds.get("uv_tanning_min", 2.0))
    swing_warn = float(thresholds.get("temp_swing_layer_warn", 10.0))

    day_pts = select_hours(bundle.hourly, day_start, day_end)
    sm = summarize_period(day_pts)
    rain_pts = [p for p in day_pts if is_rainy_point(p, rain_prob_min, rain_mm_min)]
    has_rain = bool(rain_pts)

    title_rain, umbrella_full = _format_rain_and_wind(rain_pts, sm, rain_mm_min, gust_warn, gust_severe)
    title_uv, uv_full = _format_uv_advice(day_pts, sm, uv_min, uv_tan_min, gust_warn, gust_severe)

    comfort_tag, hum_tips = (
        evaluate_humidity_tips(sm, has_rain) if feat["show_humidity_tips"] else (None, [])
    )
    cloth_text = clothing_advice(sm["min_feels"], sm["max_feels"], swing_warn)
    yest_note = format_yesterday_delta(bundle, thresholds) if feat["show_yesterday_diff"] else None
    tags = [t for t in (yest_note, comfort_tag) if t]
    tag_suffix = f"（{'，'.join(tags)}）" if tags else ""
    cloth_full = (
        f"{fmt_int(sm['min_temp'])}~{fmt_int(sm['max_temp'])}℃ / "
        f"体感**{fmt_int(sm['min_feels'])}~{fmt_int(sm['max_feels'])}℃**{tag_suffix}，{cloth_text}"
    )

    short_date = bundle.date_str[5:]
    warn_prefix = "⚠️ " if bundle.warnings else ""
    title = (
        f"{warn_prefix}{short_date} {bundle.location_name} | {sm['main_weather']} "
        f"{fmt_int(sm['min_temp'])}~{fmt_int(sm['max_temp'])}℃ | {title_rain} | {title_uv}"
    )

    sections: list[str] = [f"### {bundle.location_name}（{bundle.date_str} {sm['main_weather']}）"]
    if bundle.warnings:
        warn_lines = [f"- ⚠️ **{w.title}**" for w in bundle.warnings]
        sections.append("\n".join(warn_lines))

    decision_lines = [
        f"- ☔ **降雨**：{umbrella_full}",
        f"- ☀️ **防晒**：{uv_full}",
    ]
    if feat["show_moisturizing"]:
        decision_lines.append(f"- 💧 **保湿**：{evaluate_moisturizing(sm, thresholds)}")
    decision_lines.append(f"- 🧥 **穿衣**：{cloth_full}")
    if feat["show_running"]:
        decision_lines.append(f"- 🏃 **跑步**：{evaluate_running(bundle, thresholds)}")
    if feat["show_tomorrow_alert"]:
        tom_alert = evaluate_tomorrow_alert(bundle, thresholds)
        if tom_alert:
            decision_lines.append(f"- 📅 **明日**：{tom_alert}")
    sections.append("\n".join(decision_lines))

    table_md = render_period_table(
        bundle,
        [("早08–11", 8, 11), ("午12–16", 12, 16), ("晚17–23", 17, 23)],
    )
    sections.append(table_md)

    footer_parts: list[str] = []
    if feat["show_humidity_tips"] and sm.get("avg_humidity") is not None:
        hum_str = f"湿度{sm['avg_humidity']}%"
        if hum_tips:
            hum_str += f"({'/'.join(hum_tips)})"
        footer_parts.append(hum_str)
    if feat["show_aqi"]:
        aqi_str = (
            f"AQI {bundle.current_aqi}{bundle.current_aqi_category or aqi_category(bundle.current_aqi)}"
            if bundle.current_aqi is not None
            else "AQI暂缺"
        )
        footer_parts.append(aqi_str)
    footer_parts.append(bundle.source_label)
    sections.append("> " + " | ".join(footer_parts))
    return title, "\n\n".join(sections)


def render_noon_alert(
    bundle: WeatherBundle,
    reasons: list[str],
    thresholds: dict[str, Any],
    features: dict[str, bool] | None = None,
) -> tuple[str, str]:
    feat = {**DEFAULT_FEATURES, **(features or {})}
    short_date = bundle.date_str[5:]
    title = f"⚠️ 午间变盘 | {short_date} {bundle.location_name} 下午有明显变化"
    table_md = render_period_table(
        bundle,
        [("午12–16", 12, 16), ("晚17–23", 17, 23)],
    )
    parts = [
        f"### {bundle.location_name} 午间复核（{bundle.date_str}）",
        "\n".join(f"- {r}" for r in reasons),
    ]
    if feat["show_running"]:
        parts.append(f"- 🏃 **傍晚跑步**：{evaluate_running(bundle, thresholds)}")
    parts.append(table_md)
    parts.append(f"> {bundle.source_label}")
    return title, "\n\n".join(parts)


def _inline_md_to_html(text: str) -> str:
    escaped = html.escape(text)
    escaped = re.sub(
        r"`([^`]+)`",
        r"<code style='background:#f3f4f6;padding:1px 4px;border-radius:3px;font-size:12px;'>\1</code>",
        escaped,
    )
    escaped = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", escaped)
    escaped = re.sub(
        r"(https?://[^\s<\"'，。；）】]+)",
        r"<a href='\1' style='color:#2563eb;text-decoration:none;'>\1</a>",
        escaped,
    )
    return escaped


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
            blocks.append(f"<h4 style='margin:12px 0 4px;color:#1f2937;'>{_inline_md_to_html(line[5:])}</h4>")
            i += 1
        elif line.startswith("### "):
            blocks.append(f"<h3 style='margin:0 0 8px;color:#111827;'>{_inline_md_to_html(line[4:])}</h3>")
            i += 1
        elif line.startswith("> "):
            blocks.append(
                f"<p style='margin:10px 0 0;padding:8px 10px;background:#f3f4f6;color:#4b5563;"
                f"font-size:12px;border-radius:6px;'>{_inline_md_to_html(line[2:])}</p>"
            )
            i += 1
        elif line.startswith("- "):
            items: list[str] = []
            while i < len(lines) and lines[i].strip().startswith("- "):
                items.append(f"<li style='margin:4px 0;'>{_inline_md_to_html(lines[i].strip()[2:])}</li>")
                i += 1
            blocks.append(f"<ul style='margin:4px 0 8px;padding-left:18px;'>{''.join(items)}</ul>")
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
                    f"<{tag} style='border:1px solid #e5e7eb;padding:5px 6px;text-align:left;{bg}'>"
                    f"{_inline_md_to_html(c)}</{tag}>"
                    for c in cells
                )
                rows.append(f"<tr>{row_html}</tr>")
            blocks.append(
                f"<table style='border-collapse:collapse;width:100%;font-size:12px;margin:6px 0;'>{''.join(rows)}</table>"
            )
        else:
            blocks.append(f"<p style='margin:6px 0;'>{_inline_md_to_html(line)}</p>")
            i += 1

    body = "\n".join(blocks)
    return (
        "<!doctype html><html><body style='font-family:-apple-system,BlinkMacSystemFont,Segoe UI,PingFang SC,sans-serif;"
        f"color:#1f2937;line-height:1.55;max-width:560px;margin:0 auto;padding:10px;'>{body}</body></html>"
    )
