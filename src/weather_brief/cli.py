"""Command-line entrypoint: single/multi-location runs, encrypted snapshots, masked CI logs, and failure alerts."""

from __future__ import annotations

import argparse
import base64
import hashlib
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from weather_brief.analyzer import build_snapshot, compare_noon_snapshot
from weather_brief.config import load_config, resolve_features, resolve_locations
from weather_brief.models import WeatherBundle
from weather_brief.notifiers import dispatch_notification, send_failure_alert
from weather_brief.providers import build_weather_bundle
from weather_brief.renderer import render_morning_brief, render_noon_alert
from weather_brief.utils import (
    compute_location_hash,
    format_error_reason_suffix,
    get_local_now,
    is_truthy,
)

_SNAPSHOT_AAD = b"daily-weather-push:v1"


def _derive_snapshot_key(secret_key: str) -> bytes:
    return hashlib.sha256(secret_key.strip().encode()).digest()


def encrypt_snapshot_payload(payload: dict[str, Any], secret_key: str) -> str:
    """Encrypt snapshot JSON using AES-256-GCM (requires cryptography) for safe storage in public Actions Cache."""
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM

    key_bytes = _derive_snapshot_key(secret_key)
    nonce = os.urandom(12)
    plaintext = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    ciphertext = AESGCM(key_bytes).encrypt(nonce, plaintext, _SNAPSHOT_AAD)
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

        key_bytes = _derive_snapshot_key(secret_key)
        nonce = base64.b64decode(str(parsed["nonce"]))
        ct = base64.b64decode(str(parsed["ct"]))
        plaintext = AESGCM(key_bytes).decrypt(nonce, ct, _SNAPSHOT_AAD)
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
                    f"[warn] Resetting unreadable snapshot due to ALLOW_SNAPSHOT_KEY_ROTATION: {exc}",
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
    return f"stage={stage} type={type(exc).__name__}{format_error_reason_suffix(exc)}"


def _record_fatal_stage_error(stage: str, exc: BaseException, mask_logs: bool) -> bool:
    summary = _format_failure_summary(stage, exc)
    _write_github_output("failure_summary", summary)
    if mask_logs:
        print(f"[error] {summary}", file=sys.stderr)
        return True
    return False


def _handle_failure_alert(args: argparse.Namespace, mask_logs: bool) -> int:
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


def _read_qweather_env() -> dict[str, str | None]:
    return {
        "qweather_host": os.environ.get("QWEATHER_API_HOST", "").strip() or None,
        "qweather_developer_id": os.environ.get("QWEATHER_DEVELOPER_ID", "").strip() or None,
        "qweather_project_id": os.environ.get("QWEATHER_PROJECT_ID", "").strip() or None,
        "qweather_key_id": os.environ.get("QWEATHER_KEY_ID", "").strip() or None,
        "qweather_private_key": os.environ.get("QWEATHER_PRIVATE_KEY", "").strip() or None,
        "qweather_api_key": os.environ.get("QWEATHER_API_KEY", "").strip() or None,
    }


@dataclass(frozen=True)
class _RunContext:
    mode: str
    tz_name: str
    today_str: str
    thresholds: dict[str, Any]
    features: dict[str, bool]
    qw_env: dict[str, str | None]
    args: argparse.Namespace
    mask_logs: bool


@dataclass
class _SnapshotTracker:
    path: Path
    today_str: str
    snapshot_key: str | None
    store: dict[str, dict[str, Any]]
    saved: dict[str, dict[str, Any]]
    last_saved_hash: str
    updated: bool = False

    def persist_morning(self, bundle: WeatherBundle, thresholds: dict[str, Any], *, force_push: bool) -> bool:
        self.saved[bundle.location_hash] = build_snapshot(bundle, thresholds)
        new_snap_hash = _canonical_snapshots_hash(self.saved)
        if force_push or new_snap_hash != self.last_saved_hash:
            enc_used = _save_snapshot_store(self.path, self.today_str, self.saved, self.snapshot_key)
            self.last_saved_hash = new_snap_hash
            if not self.updated:
                self.updated = True
                _write_github_output("snapshot_updated", "true")
            return enc_used
        return bool(self.snapshot_key)


def _build_location_brief(
    ctx: _RunContext,
    bundle: WeatherBundle,
    snapshot_store: dict[str, dict[str, Any]],
    idx: int,
    total: int,
) -> tuple[str, str, int, bool] | None:
    if ctx.mode == "morning":
        title, content = render_morning_brief(bundle, ctx.thresholds, features=ctx.features)
        return title, content, 0, False

    morning_snap = snapshot_store.get(bundle.location_hash)
    should_push, reasons, _ = compare_noon_snapshot(morning_snap, bundle, ctx.thresholds)
    change_count = len(reasons)
    if not should_push and not ctx.args.force_push:
        if ctx.mask_logs:
            print(
                f"[info] idx={idx}/{total} date={ctx.today_str} mode=noon "
                f"source={bundle.source_code} auth={bundle.qweather_auth} "
                "push=skipped reason=no_significant_change"
            )
        else:
            print(f"[info] 午间复核完成（{ctx.today_str} {bundle.location_name}）：下午无显著变盘，跳过推送。")
        return None
    forced_flag = False
    if not reasons:
        forced_flag = True
        reasons = ["手动强制测试推送（下午相比早报无显著变盘）"]
    title, content = render_noon_alert(bundle, reasons, ctx.thresholds, features=ctx.features)
    return title, content, change_count, forced_flag


def _process_location(
    ctx: _RunContext,
    tracker: _SnapshotTracker,
    idx: int,
    total: int,
    loc_key: str,
    loc_cfg: dict[str, Any],
) -> str | None:
    stage = "fetch"
    try:
        if ctx.mode == "morning" and ctx.args.skip_if_sent and not ctx.args.force_push and not ctx.args.dry_run:
            loc_hash = compute_location_hash(loc_key, float(loc_cfg["lat"]), float(loc_cfg["lon"]))
            existing = tracker.store.get(loc_hash)
            if existing is not None and existing.get("date") == ctx.today_str:
                tracker.saved[loc_hash] = existing
                if ctx.mask_logs:
                    print(
                        f"[info] idx={idx}/{total} date={ctx.today_str} mode=morning "
                        "push=skipped reason=already_sent_today"
                    )
                else:
                    print(f"[info] 早报已推送过（{ctx.today_str} {loc_cfg['name']}），跳过重复发送。")
                return None

        bundle = build_weather_bundle(
            location_key=loc_key,
            loc_cfg=loc_cfg,
            tz_name=ctx.tz_name,
            target_date=ctx.today_str,
            mask_logs=ctx.mask_logs,
            **ctx.qw_env,
        )

        stage = "analyze"
        brief = _build_location_brief(ctx, bundle, tracker.store, idx, total)
        if brief is None:
            return None
        title, content, change_count, forced_flag = brief

        if ctx.args.dry_run:
            if ctx.mask_logs:
                print(
                    f"[info] idx={idx}/{total} date={ctx.today_str} mode={ctx.mode} "
                    f"source={bundle.source_code} auth={bundle.qweather_auth} push=dry_run (content masked)"
                )
            else:
                print(f"=== DRY RUN TITLE ({idx}/{total}) ===\n{title}\n")
                print(f"=== DRY RUN CONTENT ===\n{content}\n")
            return None

        stage = "notify"
        sent_channel = dispatch_notification(title, content)
        # Only persist snapshot AFTER notification succeeds; atomic per-location save
        enc_used = (
            tracker.persist_morning(bundle, ctx.thresholds, force_push=ctx.args.force_push)
            if ctx.mode == "morning"
            else False
        )

        if ctx.mask_logs:
            extra = ""
            if ctx.mode == "noon":
                extra = " forced=true" if forced_flag else f" changes={change_count}"
            elif ctx.mode == "morning":
                extra = f" snap_enc={'yes' if enc_used else 'no'}"
            print(
                f"[info] idx={idx}/{total} date={ctx.today_str} mode={ctx.mode} "
                f"source={bundle.source_code} auth={bundle.qweather_auth} "
                f"channel={sent_channel} push=sent{extra}"
            )
        else:
            print(f"[info] Notification sent via {sent_channel} ({ctx.mode}): {title}")
        return None
    except (Exception, SystemExit) as exc:
        summary = _format_failure_summary(stage, exc)
        if ctx.mask_logs:
            print(f"[error] idx={idx}/{total} {summary}", file=sys.stderr)
        else:
            print(f"[error] Location {idx}/{total} failed at {stage}: {exc}", file=sys.stderr)
        return summary


def _run(args: argparse.Namespace, mask_logs: bool) -> int:
    if args.notify_failure:
        return _handle_failure_alert(args, mask_logs)

    stage = "config"
    try:
        cfg = load_config(Path(args.config))
        tz_name = str(cfg.get("timezone", "Asia/Shanghai"))
        now = get_local_now(tz_name)
        today_str = now.strftime("%Y-%m-%d")
        mode = ("morning" if now.hour < 11 else "noon") if args.mode == "auto" else args.mode
        target_locations = resolve_locations(cfg, cli_location=args.location)
        thresholds = cfg.get("thresholds") or {}
        features = resolve_features(cfg)
    except Exception as exc:
        if _record_fatal_stage_error(stage, exc, mask_logs):
            return 1
        raise

    ctx = _RunContext(
        mode=mode,
        tz_name=tz_name,
        today_str=today_str,
        thresholds=thresholds,
        features=features,
        qw_env=_read_qweather_env(),
        args=args,
        mask_logs=mask_logs,
    )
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
        if _record_fatal_stage_error(stage, exc, mask_logs):
            return 1
        raise

    saved_snapshots: dict[str, dict[str, Any]] = (
        {k: v for k, v in snapshot_store.items() if v.get("date") == today_str}
        if mode == "morning" and args.skip_if_sent and not args.dry_run
        else {}
    )
    last_saved_hash = _canonical_snapshots_hash(saved_snapshots) if snapshot_path.exists() and saved_snapshots else ""
    tracker = _SnapshotTracker(
        path=snapshot_path,
        today_str=today_str,
        snapshot_key=snapshot_key,
        store=snapshot_store,
        saved=saved_snapshots,
        last_saved_hash=last_saved_hash,
    )

    failed_count = 0
    last_failure_summary = ""
    total = len(target_locations)
    for idx, (loc_key, loc_cfg) in enumerate(target_locations, start=1):
        failure = _process_location(ctx, tracker, idx, total, loc_key, loc_cfg)
        if failure is not None:
            failed_count += 1
            last_failure_summary = failure

    if not tracker.updated:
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
