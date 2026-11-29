"""Command-line entry point supporting single/multi-location runs, masked CI logs, and failure alerts."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

from weather_brief.analyzer import build_snapshot, compare_noon_snapshot
from weather_brief.config import load_config, resolve_features, resolve_locations
from weather_brief.notifiers import dispatch_notification, send_failure_alert
from weather_brief.providers import build_weather_bundle
from weather_brief.renderer import render_morning_brief, render_noon_alert
from weather_brief.utils import get_local_now, is_truthy, sanitize_log_text


def _load_snapshot_store(path: Path, mask_logs: bool) -> dict[str, dict[str, Any]]:
    if not path.exists():
        return {}
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return {}
        # Support both multi-location store {"snapshots": {hash: snap}} and legacy single-location snap
        if isinstance(raw.get("snapshots"), dict):
            return {str(k): v for k, v in raw["snapshots"].items() if isinstance(v, dict)}
        if "location_hash" in raw:
            return {str(raw["location_hash"]): raw}
    except Exception as exc:
        print(
            f"[warn] Failed to read morning snapshot: {sanitize_log_text(str(exc), mask_logs)}",
            file=sys.stderr,
        )
    return {}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Daily weather decision briefing.")
    parser.add_argument("--config", default="config.json", help="Path to config.json")
    parser.add_argument("--mode", choices=["auto", "morning", "noon"], default="auto")
    parser.add_argument("--location", default="", help="Override active location key(s), comma-separated")
    parser.add_argument("--snapshot", default="state/morning_snapshot.json", help="Morning snapshot JSON path")
    parser.add_argument("--dry-run", action="store_true", help="Print briefing without sending notification")
    parser.add_argument("--force-push", action="store_true", help="In noon mode, push even if no major change")
    parser.add_argument(
        "--mask-logs",
        action="store_true",
        help="Redact location name, coordinates, and message content from stdout/stderr (for public CI)",
    )
    parser.add_argument(
        "--notify-failure",
        action="store_true",
        help="Send a sanitized workflow failure alert via the configured notification channel",
    )
    parser.add_argument("--run-url", default="", help="GitHub Actions run URL for --notify-failure")
    args = parser.parse_args(argv)

    mask_logs = args.mask_logs or is_truthy(os.environ.get("MASK_LOGS"))

    if args.notify_failure:
        ch = send_failure_alert(run_url=args.run_url, mode=args.mode)
        print(f"[info] failure_alert={ch or 'skipped_no_channel'}")
        return 0

    cfg = load_config(Path(args.config))
    tz_name = str(cfg.get("timezone", "Asia/Shanghai"))
    now = get_local_now(tz_name)
    today_str = now.strftime("%Y-%m-%d")

    mode = args.mode
    if mode == "auto":
        mode = "morning" if now.hour < 11 else "noon"

    target_locations = resolve_locations(cfg, cli_location=args.location)
    thresholds = cfg.get("thresholds") or {}
    features = resolve_features(cfg)

    qweather_host = os.environ.get("QWEATHER_API_HOST", "").strip() or None
    qweather_project_id = os.environ.get("QWEATHER_PROJECT_ID", "").strip() or None
    qweather_key_id = os.environ.get("QWEATHER_KEY_ID", "").strip() or None
    qweather_private_key = os.environ.get("QWEATHER_PRIVATE_KEY", "").strip() or None
    qweather_api_key = os.environ.get("QWEATHER_API_KEY", "").strip() or None

    snapshot_path = Path(args.snapshot)
    snapshot_store = _load_snapshot_store(snapshot_path, mask_logs) if mode == "noon" else {}
    new_snapshots: dict[str, dict[str, Any]] = {}

    for idx, (loc_key, loc_cfg) in enumerate(target_locations, start=1):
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

        change_count = 0
        if mode == "morning":
            title, content = render_morning_brief(bundle, thresholds, features=features)
            new_snapshots[bundle.location_hash] = build_snapshot(bundle, thresholds)
        else:
            morning_snap = snapshot_store.get(bundle.location_hash)
            should_push, reasons, _ = compare_noon_snapshot(morning_snap, bundle, thresholds)
            change_count = len(reasons)
            if not should_push and not args.force_push:
                if mask_logs:
                    print(
                        f"[info] idx={idx}/{len(target_locations)} date={today_str} mode=noon "
                        f"source={bundle.source_code} auth={bundle.qweather_auth} "
                        f"push=skipped reason=no_significant_change"
                    )
                else:
                    print(f"[info] 午间复核完成（{today_str} {bundle.location_name}）：下午无显著变盘，跳过推送。")
                continue
            if not reasons:
                reasons = ["手动强制测试推送（下午相比早报无显著变盘）"]
            title, content = render_noon_alert(bundle, reasons, thresholds, features=features)

        if args.dry_run:
            if mask_logs:
                print(
                    f"[info] idx={idx}/{len(target_locations)} date={today_str} mode={mode} "
                    f"source={bundle.source_code} auth={bundle.qweather_auth} push=dry_run (content masked)"
                )
            else:
                print(f"=== DRY RUN TITLE ({idx}/{len(target_locations)}) ===\n{title}\n")
                print(f"=== DRY RUN CONTENT ===\n{content}\n")
            continue

        sent_channel = dispatch_notification(title, content)
        if mask_logs:
            extra = f" changes={change_count}" if mode == "noon" else ""
            print(
                f"[info] idx={idx}/{len(target_locations)} date={today_str} mode={mode} "
                f"source={bundle.source_code} auth={bundle.qweather_auth} "
                f"channel={sent_channel} push=sent{extra}"
            )
        else:
            print(f"[info] Notification sent via {sent_channel} ({mode}): {title}")

    if mode == "morning" and new_snapshots:
        snapshot_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {"date": today_str, "snapshots": new_snapshots}
        snapshot_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        if not mask_logs:
            print(f"[info] Saved morning snapshot ({len(new_snapshots)} location(s)) to {snapshot_path}")

    return 0
