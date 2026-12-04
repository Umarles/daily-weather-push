"""Command-line entrypoint: single/multi-location runs, encrypted snapshots, masked CI logs, and failure alerts."""

from __future__ import annotations

import argparse
import base64
import hashlib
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
from weather_brief.utils import (
    classify_network_error,
    compute_location_hash,
    get_local_now,
    is_truthy,
    sanitize_log_text,
)


def encrypt_snapshot_payload(payload: dict[str, Any], secret_key: str) -> str:
    """Encrypt snapshot JSON using AES-256-GCM (requires cryptography) for safe storage in public Actions Cache."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    key_bytes = hashlib.sha256(secret_key.strip().encode()).digest()
    nonce = os.urandom(12)
    plaintext = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    ciphertext = AESGCM(key_bytes).encrypt(nonce, plaintext, b"daily-weather-push:v1")
    envelope = {
        "v": 1,
        "enc": "aes-256-gcm",
        "nonce": base64.b64encode(nonce).decode("ascii"),
        "ct": base64.b64encode(ciphertext).decode("ascii"),
    }
    return json.dumps(envelope, separators=(",", ":"))


def decrypt_snapshot_payload(raw_text: str, secret_key: str | None) -> dict[str, Any]:
    parsed = json.loads(raw_text)
    if not isinstance(parsed, dict):
        return {}
    if parsed.get("enc") == "aes-256-gcm":
        if not secret_key:
            raise ValueError("Encrypted snapshot found but SNAPSHOT_KEY is not set.")
        from cryptography.hazmat.primitives.ciphers.aead import AESGCM

        key_bytes = hashlib.sha256(secret_key.strip().encode()).digest()
        nonce = base64.b64decode(str(parsed["nonce"]))
        ct = base64.b64decode(str(parsed["ct"]))
        plaintext = AESGCM(key_bytes).decrypt(nonce, ct, b"daily-weather-push:v1")
        inner = json.loads(plaintext.decode())
        return inner if isinstance(inner, dict) else {}
    return parsed


def _ensure_crypto_available() -> None:
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM  # noqa: F401


def _canonical_snapshots_hash(snapshots: dict[str, dict[str, Any]]) -> str:
    canonical = json.dumps(snapshots, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _write_github_output(key: str, value: str) -> None:
    out_path = (os.environ.get("GITHUB_OUTPUT") or "").strip()
    if not out_path:
        return
    with Path(out_path).open("a", encoding="utf-8") as fh:
        fh.write(f"{key}={value}\n")


def _load_snapshot_store(
    path: Path,
    mask_logs: bool,
    snapshot_key: str | None = None,
    allow_key_rotation: bool = False,
) -> dict[str, dict[str, Any]]:
    if not path.exists():
        return {}
    try:
        raw = decrypt_snapshot_payload(path.read_text(encoding="utf-8"), snapshot_key)
        if isinstance(raw.get("snapshots"), dict):
            return {str(k): v for k, v in raw["snapshots"].items() if isinstance(v, dict)}
        if "location_hash" in raw:
            return {str(raw["location_hash"]): raw}
        return {}
    except ImportError:
        raise
    except Exception as exc:
        if allow_key_rotation:
            if mask_logs:
                print(
                    f"[warn] stage=snapshot_load action=reset_on_rotation error={type(exc).__name__}",
                    file=sys.stderr,
                )
            else:
                print(
                    f"[warn] Resetting unreadable snapshot due to ALLOW_SNAPSHOT_KEY_ROTATION: "
                    f"{sanitize_log_text(str(exc), mask_logs)}",
                    file=sys.stderr,
                )
            return {}
        raise


def _save_snapshot_store(
    path: Path,
    today_str: str,
    snapshots: dict[str, dict[str, Any]],
    snapshot_key: str | None = None,
) -> bool:
    """Persist snapshots atomically; returns True if encrypted."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {"date": today_str, "snapshots": snapshots}
    encrypted = False
    if snapshot_key:
        text = encrypt_snapshot_payload(payload, snapshot_key)
        encrypted = True
    else:
        text = json.dumps(payload, ensure_ascii=False, indent=2)
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    tmp_path.write_text(text, encoding="utf-8")
    tmp_path.replace(path)
    return encrypted


def _format_failure_summary(stage: str, exc: BaseException) -> str:
    summary = f"stage={stage} type={type(exc).__name__}"
    reason = classify_network_error(exc)
    if reason != "other":
        summary += f" reason={reason}"
    return summary


def _run(args: argparse.Namespace, mask_logs: bool) -> int:
    if args.notify_failure:
        try:
            ch = send_failure_alert(
                run_url=args.run_url,
                mode=args.mode,
                failure_summary=args.failure_summary,
            )
            print(f"[info] failure_alert={ch or 'skipped_no_channel'}")
            return 0
        except Exception as exc:
            if mask_logs:
                print(f"[error] {_format_failure_summary('failure_alert', exc)}", file=sys.stderr)
                return 1
            raise

    stage = "config"
    try:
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
    except Exception as exc:
        summary = _format_failure_summary(stage, exc)
        _write_github_output("failure_summary", summary)
        if mask_logs:
            print(f"[error] {summary}", file=sys.stderr)
            return 1
        raise

    qweather_host = os.environ.get("QWEATHER_API_HOST", "").strip() or None
    qweather_developer_id = os.environ.get("QWEATHER_DEVELOPER_ID", "").strip() or None
    qweather_project_id = os.environ.get("QWEATHER_PROJECT_ID", "").strip() or None
    qweather_key_id = os.environ.get("QWEATHER_KEY_ID", "").strip() or None
    qweather_private_key = os.environ.get("QWEATHER_PRIVATE_KEY", "").strip() or None
    qweather_api_key = os.environ.get("QWEATHER_API_KEY", "").strip() or None
    snapshot_key = os.environ.get("SNAPSHOT_KEY", "").strip() or None
    allow_key_rotation = is_truthy(os.environ.get("ALLOW_SNAPSHOT_KEY_ROTATION"))

    snapshot_path = Path(args.snapshot)
    need_existing_snap = mode == "noon" or (mode == "morning" and args.skip_if_sent and not args.dry_run)
    need_crypto = bool(snapshot_key) and (need_existing_snap or (mode == "morning" and not args.dry_run))
    try:
        if need_crypto:
            stage = "snapshot_crypto"
            _ensure_crypto_available()
        stage = "snapshot_load"
        snapshot_store = (
            _load_snapshot_store(
                snapshot_path,
                mask_logs,
                snapshot_key,
                allow_key_rotation=allow_key_rotation,
            )
            if need_existing_snap
            else {}
        )
    except Exception as exc:
        summary = _format_failure_summary(stage, exc)
        _write_github_output("failure_summary", summary)
        if mask_logs:
            print(f"[error] {summary}", file=sys.stderr)
            return 1
        raise

    saved_snapshots: dict[str, dict[str, Any]] = (
        {k: v for k, v in snapshot_store.items() if v.get("date") == today_str}
        if mode == "morning" and args.skip_if_sent and not args.dry_run
        else {}
    )
    last_saved_hash = _canonical_snapshots_hash(saved_snapshots) if snapshot_path.exists() and saved_snapshots else ""
    snapshot_updated = False
    failed_count = 0
    last_failure_summary = ""

    for idx, (loc_key, loc_cfg) in enumerate(target_locations, start=1):
        stage = "fetch"
        try:
            if mode == "morning" and args.skip_if_sent and not args.force_push and not args.dry_run:
                loc_hash = compute_location_hash(loc_key, float(loc_cfg["lat"]), float(loc_cfg["lon"]))
                existing = snapshot_store.get(loc_hash)
                if existing is not None and existing.get("date") == today_str:
                    saved_snapshots[loc_hash] = existing
                    if mask_logs:
                        print(
                            f"[info] idx={idx}/{len(target_locations)} date={today_str} mode=morning "
                            "push=skipped reason=already_sent_today"
                        )
                    else:
                        print(f"[info] 早报已推送过（{today_str} {loc_cfg['name']}），跳过重复发送。")
                    continue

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
                qweather_developer_id=qweather_developer_id,
                mask_logs=mask_logs,
            )

            stage = "analyze"
            change_count = 0
            forced_flag = False
            if mode == "morning":
                title, content = render_morning_brief(bundle, thresholds, features=features)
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
                    forced_flag = True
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

            stage = "notify"
            sent_channel = dispatch_notification(title, content)
            if mode == "morning":
                # Only persist snapshot AFTER notification succeeds; atomic per-location save
                saved_snapshots[bundle.location_hash] = build_snapshot(bundle, thresholds)
                new_snap_hash = _canonical_snapshots_hash(saved_snapshots)
                should_write = args.force_push or (new_snap_hash != last_saved_hash)
                if should_write:
                    enc_used = _save_snapshot_store(snapshot_path, today_str, saved_snapshots, snapshot_key)
                    last_saved_hash = new_snap_hash
                    if not snapshot_updated:
                        snapshot_updated = True
                        _write_github_output("snapshot_updated", "true")
                else:
                    enc_used = bool(snapshot_key)
            else:
                enc_used = False

            if mask_logs:
                extra = ""
                if mode == "noon":
                    extra = " forced=true" if forced_flag else f" changes={change_count}"
                elif mode == "morning":
                    extra = f" snap_enc={'yes' if enc_used else 'no'}"
                print(
                    f"[info] idx={idx}/{len(target_locations)} date={today_str} mode={mode} "
                    f"source={bundle.source_code} auth={bundle.qweather_auth} "
                    f"channel={sent_channel} push=sent{extra}"
                )
            else:
                print(f"[info] Notification sent via {sent_channel} ({mode}): {title}")
        except (Exception, SystemExit) as exc:
            failed_count += 1
            summary = _format_failure_summary(stage, exc)
            last_failure_summary = summary
            if mask_logs:
                print(
                    f"[error] idx={idx}/{len(target_locations)} {summary}",
                    file=sys.stderr,
                )
            else:
                print(
                    f"[error] Location {idx}/{len(target_locations)} failed at {stage}: {exc}",
                    file=sys.stderr,
                )

    if not snapshot_updated:
        _write_github_output("snapshot_updated", "false")
    if failed_count and last_failure_summary:
        _write_github_output("failure_summary", last_failure_summary)
    return 1 if failed_count else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Daily weather decision push.")
    parser.add_argument("--config", default="config.json", help="Path to config.json")
    parser.add_argument("--mode", choices=["auto", "morning", "noon"], default="auto")
    parser.add_argument("--location", default="", help="Override active location key(s), comma-separated")
    parser.add_argument("--snapshot", default="state/morning_snapshot.json", help="Morning snapshot JSON path")
    parser.add_argument("--dry-run", action="store_true", help="Print briefing without sending notification or writing cache")
    parser.add_argument("--force-push", action="store_true", help="In noon mode, push even if no major change; in morning mode, ignore --skip-if-sent")
    parser.add_argument(
        "--skip-if-sent",
        action="store_true",
        help="In morning mode, skip locations that already have a valid snapshot for today",
    )
    parser.add_argument(
        "--mask-logs",
        action="store_true",
        help="Redact location name, coordinates, raw errors, and content from stdout/stderr",
    )
    parser.add_argument(
        "--notify-failure",
        action="store_true",
        help="Send a sanitized workflow failure alert via the configured notification channel",
    )
    parser.add_argument("--run-url", default="", help="GitHub Actions run URL for --notify-failure")
    parser.add_argument(
        "--failure-summary",
        default="",
        help="Whitelisted sanitized failure diagnostic summary for --notify-failure",
    )
    args = parser.parse_args(argv)

    # Default-safe on GitHub Actions even if --mask-logs flag is accidentally omitted
    mask_logs = args.mask_logs or is_truthy(os.environ.get("MASK_LOGS")) or is_truthy(os.environ.get("GITHUB_ACTIONS"))
    return _run(args, mask_logs=mask_logs)
