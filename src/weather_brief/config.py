"""Configuration loading, feature toggles, and multi-location resolution."""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

DEFAULT_FEATURES: dict[str, bool] = {
    "show_moisturizing": True,
    "show_running": True,
    "show_aqi": True,
    "show_yesterday_diff": True,
    "show_tomorrow_alert": True,
    "show_humidity_tips": True,
}


def load_config(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


def resolve_features(cfg: dict[str, Any] | None = None) -> dict[str, bool]:
    merged = dict(DEFAULT_FEATURES)
    if cfg and isinstance(cfg.get("features"), dict):
        for k in DEFAULT_FEATURES:
            if k in cfg["features"]:
                merged[k] = bool(cfg["features"][k])
    return merged


def resolve_locations(
    cfg: dict[str, Any],
    cli_location: str = "",
    env: dict[str, str] | None = None,
) -> list[tuple[str, dict[str, Any]]]:
    """Resolve one or more target locations (supports comma-separated ACTIVE_LOCATION)."""
    env_map = os.environ if env is None else env

    # 1. Single-location direct env override (highest precedence when lat & lon provided)
    direct_lat = (env_map.get("LOCATION_LAT") or "").strip()
    direct_lon = (env_map.get("LOCATION_LON") or "").strip()
    if direct_lat and direct_lon:
        direct_name = (env_map.get("LOCATION_NAME") or "自定义地点").strip()
        return [
            (
                "custom",
                {
                    "name": direct_name,
                    "lat": float(direct_lat),
                    "lon": float(direct_lon),
                },
            )
        ]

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

    raw_active = (cli_location or env_map.get("ACTIVE_LOCATION") or "").strip()
    if not raw_active:
        if secret_loc_keys:
            if len(secret_loc_keys) > 1:
                print(
                    "::warning::Multiple locations configured in LOCATIONS_JSON without ACTIVE_LOCATION; "
                    "defaulting to first entry.",
                    file=sys.stderr,
                )
            keys = [secret_loc_keys[0]]
        else:
            keys = [str(cfg.get("active_location") or "beijing").strip()]
    else:
        keys = [k.strip() for k in re.split(r"[,;]+", raw_active) if k.strip()]

    # Deduplicate while preserving order
    resolved: list[tuple[str, dict[str, Any]]] = []
    seen: set[str] = set()
    for key in keys:
        if key in seen:
            continue
        if key not in locations:
            raise ValueError("Selected location key not found in config.json or LOCATIONS_JSON.")
        seen.add(key)
        resolved.append((key, locations[key]))

    if not resolved:
        raise ValueError("No valid location resolved.")
    return resolved


def resolve_location(
    cfg: dict[str, Any],
    cli_location: str = "",
    env: dict[str, str] | None = None,
) -> tuple[str, dict[str, Any]]:
    return resolve_locations(cfg, cli_location=cli_location, env=env)[0]
