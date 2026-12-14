import base64
import contextlib
import http.client
import io
import json
import socket
import ssl
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

_SRC = str(Path(__file__).resolve().parent.parent / "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from weather_brief import analyzer, cli, config, notifiers, providers, renderer, utils  # noqa: E402
from weather_brief.models import HourlyPoint, WarningItem, WeatherBundle  # noqa: E402
from weather_brief.providers import open_meteo as open_meteo_mod  # noqa: E402
from weather_brief.providers.open_meteo import adjust_uv_for_clouds  # noqa: E402
from weather_brief.providers.qweather import generate_qweather_jwt, resolve_qweather_auth  # noqa: E402


class _FakeHTTPResponse:
    def __init__(self, payload: bytes = b'{"ok": true}', headers: dict[str, str] | None = None) -> None:
        self._payload = payload
        self.headers: dict[str, str] = headers or {}

    def __enter__(self) -> "_FakeHTTPResponse":
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def read(self) -> bytes:
        return self._payload


CITY_PRESETS: dict[str, tuple[str, float, float]] = {
    "beijing": ("北京", 39.9042, 116.4074),
    "shanghai": ("上海", 31.2304, 121.4737),
}


def _b64url_decode(segment: str) -> bytes:
    padding = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(segment + padding)


def make_day(
    temp: float = 16.0,
    feels: float = 15.0,
    gust: float = 18.0,
    wind: float = 10.0,
    uv: float = 1.5,
    rain_prob: int = 5,
    rain_mm: float = 0.0,
    humidity: int | None = 50,
    aqi: int = 45,
    location_key: str = "beijing",
    location_name: str = "北京",
    lat: float = 39.9042,
    lon: float = 116.4074,
    sunset: str | None = "17:20",
    warnings: list[WarningItem] | None = None,
    date_str: str = "2026-11-29",
) -> WeatherBundle:
    hourly = [
        HourlyPoint(
            hour=h,
            date_str=date_str,
            temp=temp,
            feels_like=feels,
            weather_text="晴" if rain_prob < 40 else "小雨",
            wind_speed=wind,
            wind_gust=gust,
            uv_index=uv if 10 <= h <= 15 else 0.2,
            rain_prob=rain_prob,
            rain_mm=rain_mm,
            humidity=humidity,
            pm25=20.0,
            cn_aqi=aqi,
        )
        for h in range(24)
    ]
    return WeatherBundle(
        location_key=location_key,
        location_name=location_name,
        location_hash=utils.compute_location_hash(location_key, lat, lon),
        date_str=date_str,
        hourly=hourly,
        sunset=sunset,
        warnings=warnings or [],
        current_aqi=aqi,
        current_aqi_category=utils.aqi_category(aqi),
        source_label="Open-Meteo",
    )


def make_city_day(city: str, date_str: str = "2026-11-29", **kwargs: object) -> WeatherBundle:
    name, lat, lon = CITY_PRESETS[city]
    return make_day(location_key=city, location_name=name, lat=lat, lon=lon, date_str=date_str, **kwargs)  # type: ignore[arg-type]


def write_test_config(tmpdir: Path, *, include_shanghai: bool = True) -> Path:
    cities = ("beijing", "shanghai") if include_shanghai else ("beijing",)
    locations = {
        key: {"name": CITY_PRESETS[key][0], "lat": CITY_PRESETS[key][1], "lon": CITY_PRESETS[key][2]}
        for key in cities
    }
    cfg_file = tmpdir / "config.json"
    cfg_file.write_text(
        json.dumps(
            {
                "active_location": "beijing",
                "timezone": "Asia/Shanghai",
                "locations": locations,
                "thresholds": DEFAULT_THRESHOLDS,
            }
        ),
        encoding="utf-8",
    )
    return cfg_file


def make_fake_now(date_str: str, hour: int = 7) -> mock.MagicMock:
    fake_now = mock.MagicMock()
    fake_now.strftime.return_value = date_str
    fake_now.hour = hour
    return fake_now


def _cli_args(
    cfg_file: Path,
    mode: str = "morning",
    *,
    snapshot: Path | None = None,
    location: str | None = None,
    flags: tuple[str, ...] = (),
) -> list[str]:
    argv = ["--config", str(cfg_file), "--mode", mode]
    if location:
        argv.extend(["--location", location])
    if snapshot is not None:
        argv.extend(["--snapshot", str(snapshot)])
    argv.extend(flags)
    return argv


DEFAULT_THRESHOLDS = {
    "day_start_hour": 8,
    "day_end_hour": 23,
    "afternoon_start_hour": 12,
    "rain_prob_min": 40,
    "rain_mm_min": 0.1,
    "gust_umbrella_warn": 29,
    "gust_severe": 39,
    "uv_sunscreen_min": 3.0,
    "uv_tanning_min": 2.0,
    "temp_swing_layer_warn": 10.0,
    "run_start_hour": 17,
    "run_end_hour": 22,
    "run_aqi_good": 100,
    "run_aqi_bad": 150,
    "tomorrow_alert": {
        "temp_drop_min": 5.0,
        "rain_mm_min": 5.0,
        "gust_min": 29,
    },
    "noon_diff": {
        "rain_prob_jump": 20,
        "rain_prob_cross": 40,
        "rain_mm_new": 0.5,
        "gust_cross": 29,
        "gust_jump": 10,
        "uv_cross": 3.0,
        "feels_drop": 4.0,
    },
}


class WeatherBriefTests(unittest.TestCase):
    def test_beaufort_boundaries(self) -> None:
        self.assertEqual(utils.beaufort_level(19), 3)
        self.assertEqual(utils.beaufort_level(20), 4)
        self.assertEqual(utils.beaufort_level(28), 4)
        self.assertEqual(utils.beaufort_level(29), 5)
        self.assertEqual(utils.beaufort_level(38), 5)
        self.assertEqual(utils.beaufort_level(39), 6)

    def test_pm25_to_cn_aqi(self) -> None:
        self.assertEqual(utils.pm25_to_cn_aqi(0), 0)
        self.assertEqual(utils.pm25_to_cn_aqi(35), 50)
        self.assertEqual(utils.pm25_to_cn_aqi(75), 100)
        self.assertEqual(utils.pm25_to_cn_aqi(115), 150)

    def test_hour_ranges(self) -> None:
        self.assertEqual(utils.format_hour_ranges([10, 11, 12, 14]), "10:00–13:00、14:00–15:00")
        self.assertEqual(utils.format_hour_ranges([10, 11, 12], compact=True), "10–13点")
        self.assertEqual(utils.format_hour_ranges([]), "无")

    def test_morning_brief_uv_gust_sunset_and_mobile_table(self) -> None:
        windy_uv = make_day(uv=4.2, gust=31.0, rain_prob=10, humidity=34, sunset="17:20")
        title, content = renderer.render_morning_brief(windy_uv, DEFAULT_THRESHOLDS)
        self.assertIn("无雨", title)
        self.assertIn("防晒(UV4)", title)
        self.assertIn("10–16点", content)
        self.assertIn("不建议打伞防晒", content)
        self.assertNotIn("km/h", content)
        self.assertIn("17:20日落", content)
        self.assertIn("💧 **保湿**", content)
        self.assertIn("湿度34%(宜晾晒)", content)
        self.assertNotIn("偏干注意保湿", content)
        self.assertIn("| 时段 | 温/体感 | UV/雨 |", content)

        calm_uv = make_day(uv=3.6, gust=22.0, rain_prob=0)
        _, calm_content = renderer.render_morning_brief(calm_uv, DEFAULT_THRESHOLDS)
        self.assertIn("可打伞防晒", calm_content)

    def test_rain_intensity_shoe_warning_and_wet_cold(self) -> None:
        self.assertEqual(analyzer.classify_rain_intensity(0.2, 0.6), ("零星小雨", False))
        self.assertEqual(analyzer.classify_rain_intensity(1.2, 3.0), ("小雨", False))
        self.assertEqual(analyzer.classify_rain_intensity(3.0, 6.0), ("中雨", True))
        self.assertEqual(analyzer.classify_rain_intensity(9.5, 20.0), ("大雨", True))

        wet_cold = make_day(temp=6.0, feels=4.0, rain_prob=80, rain_mm=0.6, humidity=85)
        title, content = renderer.render_morning_brief(wet_cold, DEFAULT_THRESHOLDS)
        self.assertIn("带伞(中雨)", title)
        self.assertIn("慎穿网面鞋", content)
        self.assertIn("湿冷注意防风保暖", content)
        self.assertIn("不宜室外晾晒", content)

    def test_noon_diff_skips_when_stable(self) -> None:
        morning = make_day(rain_prob=10, gust=20, uv=2.2, feels=15)
        snap = analyzer.build_snapshot(morning, DEFAULT_THRESHOLDS)
        self.assertNotIn("location_name", snap)
        noon_same = make_day(rain_prob=15, gust=22, uv=2.5, feels=14)
        should_push, reasons, _ = analyzer.compare_noon_snapshot(snap, noon_same, DEFAULT_THRESHOLDS)
        self.assertFalse(should_push)
        self.assertEqual(reasons, [])

    def test_noon_diff_triggers_on_all_five_changes(self) -> None:
        morning = make_day(rain_prob=10, gust=20, uv=2.0, feels=16)
        snap = analyzer.build_snapshot(morning, DEFAULT_THRESHOLDS)

        noon_rain = make_day(rain_prob=55, rain_mm=1.2, gust=20, uv=2.0, feels=16)
        ok, reasons, _ = analyzer.compare_noon_snapshot(snap, noon_rain, DEFAULT_THRESHOLDS)
        self.assertTrue(ok)
        self.assertTrue(any("降雨" in r for r in reasons))

        noon_gust = make_day(rain_prob=10, gust=32, uv=2.0, feels=16)
        ok, reasons, _ = analyzer.compare_noon_snapshot(snap, noon_gust, DEFAULT_THRESHOLDS)
        self.assertTrue(ok)
        self.assertTrue(any("风力" in r for r in reasons))

        noon_uv = make_day(rain_prob=10, gust=20, uv=3.8, feels=16)
        ok, reasons, _ = analyzer.compare_noon_snapshot(snap, noon_uv, DEFAULT_THRESHOLDS)
        self.assertTrue(ok)
        self.assertTrue(any("UV" in r for r in reasons))

        noon_cold = make_day(rain_prob=10, gust=20, uv=2.0, feels=11)
        ok, reasons, _ = analyzer.compare_noon_snapshot(snap, noon_cold, DEFAULT_THRESHOLDS)
        self.assertTrue(ok)
        self.assertTrue(any("转冷" in r for r in reasons))

        noon_warn = make_day(
            rain_prob=10,
            gust=20,
            uv=2.0,
            feels=16,
            warnings=[WarningItem("w1", "北京市气象台发布大风蓝色预警", "Blue", "大风", "...")],
        )
        ok, reasons, _ = analyzer.compare_noon_snapshot(snap, noon_warn, DEFAULT_THRESHOLDS)
        self.assertTrue(ok)
        self.assertTrue(any("新增预警" in r for r in reasons))

    def test_noon_diff_ignores_mismatched_location_snapshot(self) -> None:
        morning_bj = make_day(location_key="beijing", location_name="北京", lat=39.9042, lon=116.4074, feels=25)
        snap_bj = analyzer.build_snapshot(morning_bj, DEFAULT_THRESHOLDS)
        noon_sh = make_day(location_key="shanghai", location_name="上海", lat=31.2304, lon=121.4737, feels=15)
        ok, reasons, _ = analyzer.compare_noon_snapshot(snap_bj, noon_sh, DEFAULT_THRESHOLDS)
        self.assertFalse(ok)
        self.assertEqual(reasons, [])

    def test_qweather_eddsa_jwt_roundtrip(self) -> None:
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        priv = Ed25519PrivateKey.generate()
        pub = priv.public_key()
        pem = priv.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        ).decode()

        escaped_pem = pem.replace("\n", "\\n")
        token = generate_qweather_jwt("PROJ123", "KID456", escaped_pem, now_ts=1795920000, developer_id="Q12345ABCD")
        parts = token.split(".")
        self.assertEqual(len(parts), 3)

        header = json.loads(_b64url_decode(parts[0]).decode())
        payload = json.loads(_b64url_decode(parts[1]).decode())
        sig = _b64url_decode(parts[2])

        self.assertEqual(header, {"alg": "EdDSA", "kid": "KID456"})
        self.assertEqual(payload, {"iss": "Q12345ABCD", "sub": "PROJ123", "iat": 1795919970, "exp": 1795920900})
        pub.verify(sig, f"{parts[0]}.{parts[1]}".encode("ascii"))

        auth_type, headers = resolve_qweather_auth(
            "demo.qweatherapi.com", "PROJ123", "KID456", pem, "LEGACY_KEY", developer_id="Q12345ABCD"
        )
        self.assertEqual(auth_type, "jwt")
        self.assertTrue(headers["Authorization"].startswith("Bearer "))

    def test_multi_location_secret_resolution(self) -> None:
        cfg = {
            "active_location": "beijing",
            "locations": {"beijing": {"name": "北京", "lat": 39.9042, "lon": 116.4074}},
        }
        env = {
            "LOCATIONS_JSON": json.dumps(
                {
                    "spot_a": {"name": "测试点A", "lat": 31.1, "lon": 121.2},
                    "spot_b": {"name": "测试点B", "lat": 22.5, "lon": 114.0},
                }
            ),
            "ACTIVE_LOCATION": "spot_a, spot_b, spot_a",
        }
        locs = config.resolve_locations(cfg, env=env)
        self.assertEqual([k for k, _ in locs], ["spot_a", "spot_b"])

        env2 = {"LOCATION_NAME": "单点", "LOCATION_LAT": "30.1234", "LOCATION_LON": "120.5678"}
        k, loc = config.resolve_location(cfg, env=env2)
        self.assertEqual(k, "custom")
        self.assertAlmostEqual(loc["lat"], 30.1234)

    def test_sanitize_log_text_and_no_negative_zero(self) -> None:
        msg = "HTTP error at https://demo.qweatherapi.com/v7/weather/24h?location=116.41,39.90 (lat=39.9042)"
        redacted = utils.sanitize_log_text(msg, mask_logs=True)
        self.assertNotIn("demo.qweatherapi.com", redacted)
        self.assertNotIn("116.41", redacted)
        self.assertNotIn("39.9042", redacted)

        bundle = make_day(temp=-0.2, feels=-0.3)
        title, content = renderer.render_morning_brief(bundle, DEFAULT_THRESHOLDS)
        self.assertNotIn("-0", title)
        self.assertNotIn("-0", content)

    def test_notify_channel_resolution_html_and_failure_alert(self) -> None:
        self.assertEqual(
            notifiers.resolve_notify_channel(
                {"PUSHPLUS_TOKEN": "p1", "WXPUSHER_APP_TOKEN": "AT_1", "WXPUSHER_UID": "UID_1"}
            ),
            "wxpusher",
        )
        self.assertEqual(
            notifiers.resolve_notify_channel({"PUSHPLUS_TOKEN": "p1", "SMTP_USER": "a@qq.com", "SMTP_PASS": "secret"}),
            "email",
        )
        self.assertEqual(notifiers.resolve_notify_channel({"PUSHPLUS_TOKEN": "p1"}), "pushplus")
        self.assertEqual(notifiers.infer_smtp_host("demo@qq.com"), "smtp.qq.com")
        html_out = renderer.markdown_to_email_html("### 标题\n- **防晒**：需要\n| 时段 | UV |\n| :--- | :--- |\n| 午 | 4.0 |")
        self.assertIn("<strong>防晒</strong>", html_out)
        self.assertIn("<table", html_out)

        with mock.patch.object(notifiers, "dispatch_notification", return_value="wxpusher") as m_disp:
            ch = notifiers.send_failure_alert(
                run_url="https://github.com/example/repo/actions/runs/1",
                mode="morning",
                env={"WXPUSHER_APP_TOKEN": "AT_1", "WXPUSHER_UID": "UID_1"},
            )
            self.assertEqual(ch, "wxpusher")
            m_disp.assert_called_once()
            self.assertIn("运行失败", m_disp.call_args.args[0])

    def test_uv_cloud_adjustment_and_table_range(self) -> None:
        self.assertEqual(adjust_uv_for_clouds(3.7, 3.7, 0), 3.7)
        self.assertEqual(adjust_uv_for_clouds(4.0, 4.0, 100), 1.8)
        self.assertEqual(adjust_uv_for_clouds(2.1, 4.0, 90), 2.1)

        bundle = make_day(uv=3.6)
        bundle.hourly[16].uv_index = 0.4
        _, content = renderer.render_morning_brief(bundle, DEFAULT_THRESHOLDS)
        self.assertIn("0.4~3.6", content)

    def test_yesterday_diff_tomorrow_alert_and_feature_toggles(self) -> None:
        today = make_day(feels=14.0, gust=18.0, humidity=35)
        today.yesterday_hourly = make_day(feels=19.0).hourly
        today.tomorrow_hourly = make_day(feels=7.0, rain_prob=80, rain_mm=0.6, gust=31.0).hourly

        _, content = renderer.render_morning_brief(today, DEFAULT_THRESHOLDS)
        self.assertIn("比昨冷5℃", content)
        self.assertIn("📅 **明日**", content)
        self.assertIn("降温约", content)
        self.assertIn("大风", content)

        _, slim = renderer.render_morning_brief(
            today,
            DEFAULT_THRESHOLDS,
            features={
                "show_moisturizing": False,
                "show_running": False,
                "show_aqi": False,
                "show_yesterday_diff": False,
                "show_tomorrow_alert": False,
                "show_humidity_tips": False,
            },
        )
        self.assertNotIn("保湿", slim)
        self.assertNotIn("跑步", slim)
        self.assertNotIn("AQI", slim)
        self.assertNotIn("比昨", slim)
        self.assertNotIn("📅", slim)
        self.assertNotIn("湿度", slim)

        today.tomorrow_hourly = make_day(feels=13.0, rain_prob=10, rain_mm=0.0, gust=18.0).hourly
        self.assertIsNone(analyzer.evaluate_tomorrow_alert(today, DEFAULT_THRESHOLDS))

    def test_http_get_json_retries_transient_only(self) -> None:
        err_503 = urllib.error.HTTPError("https://example.com", 503, "Service Unavailable", {}, io.BytesIO(b"{}"))
        with (
            mock.patch("urllib.request.urlopen", side_effect=[err_503, _FakeHTTPResponse()]) as m_open,
            mock.patch("time.sleep") as m_sleep,
        ):
            data = utils.http_get_json("https://example.com", retries=2, backoff_base=0.01)
            self.assertEqual(data, {"ok": True})
            self.assertEqual(m_open.call_count, 2)
            self.assertEqual(m_sleep.call_count, 1)

        err_401 = urllib.error.HTTPError(
            "https://example.com",
            401,
            "Unauthorized",
            {},
            io.BytesIO(b'{"error":{"title":"Unauthorized","detail":"Invalid KID"}}'),
        )
        with (
            mock.patch("urllib.request.urlopen", side_effect=[err_401]) as m_open2,
            mock.patch("time.sleep") as m_sleep2,
        ):
            with self.assertRaises(RuntimeError) as ctx:
                utils.http_get_json("https://example.com", retries=2, backoff_base=0.01)
            self.assertIn("Invalid KID", str(ctx.exception))
            self.assertEqual(m_open2.call_count, 1)
            self.assertEqual(m_sleep2.call_count, 0)

        # Truncated error body (IncompleteRead) must not replace the HTTP status RuntimeError
        class _BrokenErrorFP:
            def read(self) -> bytes:
                raise http.client.IncompleteRead(b"partial")

            def close(self) -> None:
                return None

        err_truncated = urllib.error.HTTPError(
            "https://example.com", 503, "Service Unavailable", {}, _BrokenErrorFP()  # type: ignore[arg-type]
        )
        with mock.patch("urllib.request.urlopen", side_effect=[err_truncated]):
            with self.assertRaises(RuntimeError) as ctx_trunc:
                utils.http_get_json("https://example.com", retries=0)
        self.assertEqual(str(ctx_trunc.exception), "HTTP 503 Service Unavailable")
        self.assertEqual(utils.classify_network_error(ctx_trunc.exception), "http_503")

    def test_clothing_large_swing_snow_and_rain_window_wind(self) -> None:
        # Morning 8C / Afternoon 25C must not recommend plain T-shirt
        adv = analyzer.clothing_advice(8.0, 25.0, 10.0)
        self.assertIn("早晚厚外套", adv)
        self.assertNotIn("短袖为主", adv)
        # Cold morning with large diurnal swing should keep warm outer layer
        self.assertIn("轻羽绒/厚外套", analyzer.clothing_advice(3.0, 14.0, 10.0))
        self.assertIn("厚外套/防风夹克", analyzer.clothing_advice(6.0, 21.0, 10.0))

        # 45% probability with 0mm precipitation -> "备伞" instead of "零星小雨"
        prob_only = make_day(rain_prob=45, rain_mm=0.0, gust=15.0)
        title, content = renderer.render_morning_brief(prob_only, DEFAULT_THRESHOLDS)
        self.assertIn("备伞", title)
        self.assertIn("可能有雨", content)
        self.assertNotIn("零星小雨", content)

        # Snow should never be labeled as rain
        snow_day = make_day(temp=-1.0, feels=-4.0, rain_prob=80, rain_mm=0.5, gust=16.0)
        for p in snow_day.hourly:
            p.weather_text = "中雪"
        title_s, content_s = renderer.render_morning_brief(snow_day, DEFAULT_THRESHOLDS)
        self.assertIn("带伞(雪)", title_s)
        self.assertIn("降雪/雨夹雪", content_s)
        self.assertNotIn("中雨", content_s)

        # Calm during morning rain, windy at dry night -> no rain-window wind warning, but still warn non-rain gust
        split_wind = make_day(rain_prob=0, rain_mm=0.0, gust=12.0)
        split_wind.hourly[9].rain_prob = 70
        split_wind.hourly[9].rain_mm = 1.0
        split_wind.hourly[9].wind_gust = 12.0
        split_wind.hourly[21].wind_gust = 35.0
        _, content_w = renderer.render_morning_brief(split_wind, DEFAULT_THRESHOLDS)
        self.assertNotIn("降雨时段风偏大", content_w)
        self.assertIn("另有5级大风(@21点)注意防风", content_w)

    def test_snapshot_encryption_roundtrip(self) -> None:
        from cryptography.exceptions import InvalidTag

        sample = {"date": "2026-11-29", "snapshots": {"abc123": {"afternoon": {"max_temp": 21.0}}}}
        enc_text = cli.encrypt_snapshot_payload(sample, "super-secret-snapshot-key")
        self.assertNotIn("abc123", enc_text)
        self.assertNotIn("21.0", enc_text)
        dec = cli.decrypt_snapshot_payload(enc_text, "super-secret-snapshot-key")
        self.assertEqual(dec, sample)
        with self.assertRaises(InvalidTag):
            cli.decrypt_snapshot_payload(enc_text, "wrong-key")
        with self.assertRaises(ValueError):
            cli.decrypt_snapshot_payload(enc_text, None)

    def test_cli_dry_run_no_snapshot_partial_failure_and_masked_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            snap_file = tmp_path / "snap.json"
            cfg_file = write_test_config(tmp_path)
            b_bj = make_city_day("beijing")
            b_sh = make_city_day("shanghai")

            # 1. Dry-run must NEVER create snapshot file
            with mock.patch.object(cli, "build_weather_bundle", return_value=b_bj):
                rc = cli.main(_cli_args(cfg_file, snapshot=snap_file, flags=("--dry-run",)))
            self.assertEqual(rc, 0)
            self.assertFalse(snap_file.exists())

            # 2. Multi-location: loc1 succeeds, loc2 notify fails -> loc1 snapshot STILL persisted, exit 1
            with (
                mock.patch.object(cli, "build_weather_bundle", side_effect=[b_bj, b_sh]),
                mock.patch.object(cli, "dispatch_notification", side_effect=["wxpusher", RuntimeError("boom")]),
            ):
                rc2 = cli.main(
                    _cli_args(cfg_file, location="beijing,shanghai", snapshot=snap_file, flags=("--mask-logs",))
                )
            self.assertEqual(rc2, 1)
            self.assertTrue(snap_file.exists())
            saved = json.loads(snap_file.read_text(encoding="utf-8"))
            self.assertIn(b_bj.location_hash, saved["snapshots"])
            self.assertNotIn(b_sh.location_hash, saved["snapshots"])

            # 3. Masked config error must NOT leak raw LOCATIONS_JSON secret text
            stderr_buf = io.StringIO()
            with (
                mock.patch.dict("os.environ", {"LOCATIONS_JSON": "secret-campus-broken-json"}, clear=False),
                contextlib.redirect_stderr(stderr_buf),
            ):
                rc3 = cli.main(_cli_args(cfg_file, flags=("--mask-logs",)))
            self.assertEqual(rc3, 1)
            self.assertNotIn("secret-campus", stderr_buf.getvalue())
            self.assertIn("stage=config", stderr_buf.getvalue())

    def test_noon_rain_escalation_provider_masking_and_email_polish(self) -> None:
        # 1. Morning light drizzle (45% / 0.2mm total) escalating to heavy afternoon rain (12mm total)
        morning = make_day(rain_prob=0, rain_mm=0.0, gust=18, uv=2.0, feels=16)
        morning.hourly[14].rain_prob = 45
        morning.hourly[14].rain_mm = 0.2
        snap = analyzer.build_snapshot(morning, DEFAULT_THRESHOLDS)

        noon_mild = make_day(rain_prob=0, rain_mm=0.0, gust=18, uv=2.0, feels=16)
        noon_mild.hourly[14].rain_prob = 50
        noon_mild.hourly[14].rain_mm = 1.0
        ok_mild, _, _ = analyzer.compare_noon_snapshot(snap, noon_mild, DEFAULT_THRESHOLDS)
        self.assertFalse(ok_mild)

        noon_heavy = make_day(rain_prob=0, rain_mm=0.0, gust=18, uv=2.0, feels=16)
        noon_heavy.hourly[14].rain_prob = 90
        noon_heavy.hourly[14].rain_mm = 12.0
        ok_heavy, reasons_heavy, _ = analyzer.compare_noon_snapshot(snap, noon_heavy, DEFAULT_THRESHOLDS)
        self.assertTrue(ok_heavy)
        self.assertTrue(any("降雨明显加重" in r for r in reasons_heavy))

        # 2. Provider warning under mask_logs=True must only emit whitelisted error type
        om_pts = {p.hour: p for p in morning.hourly}
        stderr_buf = io.StringIO()
        with (
            mock.patch.object(providers, "fetch_open_meteo", return_value=(om_pts, {}, {}, "06:30", "17:20")),
            mock.patch.object(
                providers,
                "resolve_qweather_auth",
                side_effect=RuntimeError("private-host.qweatherapi.com 30,114 secret-detail"),
            ),
            contextlib.redirect_stderr(stderr_buf),
        ):
            bundle = providers.build_weather_bundle(
                location_key="beijing",
                loc_cfg={"name": "北京", "lat": 39.9042, "lon": 116.4074},
                tz_name="Asia/Shanghai",
                target_date="2026-11-29",
                qweather_host="private-host.qweatherapi.com",
                qweather_api_key="dummy",
                mask_logs=True,
            )
        self.assertEqual(bundle.qweather_error, "RuntimeError")
        self.assertIn("source=qweather stage=overlay fallback=open-meteo error=RuntimeError", stderr_buf.getvalue())
        self.assertNotIn("private-host", stderr_buf.getvalue())
        self.assertNotIn("secret-detail", stderr_buf.getvalue())

        # 3. Email HTML renders inline code + clickable URLs, and SMTP splits multi-recipients
        html_out = renderer.markdown_to_email_html(
            "- 模式：`morning`\n- 链接：https://github.com/Umarles/daily-weather-push"
        )
        self.assertIn("<code ", html_out)
        self.assertIn("href='https://github.com/Umarles/daily-weather-push'", html_out)

        fake_server = mock.MagicMock()
        fake_ctx = mock.MagicMock()
        fake_ctx.__enter__.return_value = fake_server
        with mock.patch("smtplib.SMTP_SSL", return_value=fake_ctx):
            notifiers.send_email_smtp(
                smtp_user="sender@qq.com",
                smtp_pass="pass",
                title="test",
                content="body",
                smtp_to="a@example.com, b@example.com; c@example.com",
            )
        fake_server.sendmail.assert_called_once()
        self.assertEqual(fake_server.sendmail.call_args.args[1], ["a@example.com", "b@example.com", "c@example.com"])

    def test_dew_point_and_four_tier_moisturizing(self) -> None:
        self.assertAlmostEqual(utils.compute_dew_point(20.0, 50.0), 9.3, places=1)
        self.assertAlmostEqual(utils.compute_dew_point(5.0, 75.0), 0.9, places=1)
        self.assertAlmostEqual(utils.compute_dew_point(28.0, 75.0), 23.2, places=1)

        # Tier 4: Heavy (dry cold + strong wind)
        heavy_day = make_day(temp=2.0, feels=-2.0, humidity=28, gust=36.0)
        _, heavy_content = renderer.render_morning_brief(heavy_day, DEFAULT_THRESHOLDS)
        self.assertIn("**重点保湿**", heavy_content)
        self.assertIn("5级风", heavy_content)

        # Tier 3: Enhanced (southern wet-cold: high RH 75% but low dew point ~0.9C!)
        wet_cold = make_day(temp=5.0, feels=3.0, humidity=75, gust=18.0)
        _, wet_cold_content = renderer.render_morning_brief(wet_cold, DEFAULT_THRESHOLDS)
        self.assertIn("**加强保湿**", wet_cold_content)
        self.assertIn("低温含水量低", wet_cold_content)

        # Tier 2: Standard (mild comfortable day)
        mild_day = make_day(temp=19.0, feels=19.0, humidity=55, gust=15.0)
        _, mild_content = renderer.render_morning_brief(mild_day, DEFAULT_THRESHOLDS)
        self.assertIn("**常规保湿**", mild_content)

        # Tier 1: Light (hot humid summer)
        humid_summer = make_day(temp=30.0, feels=33.0, humidity=75, gust=12.0)
        _, summer_content = renderer.render_morning_brief(humid_summer, DEFAULT_THRESHOLDS)
        self.assertIn("**清爽保湿**", summer_content)
        self.assertIn("湿热易出油", summer_content)

    def test_two_tier_uv_sunscreen_and_tanning_advice(self) -> None:
        # Both >= 3.0 core hours (11-14) and 2.0-2.9 tanning hours (10, 14)
        mixed = make_day(uv=0.2, gust=18.0)
        for h, val in [(10, 2.4), (11, 3.4), (12, 3.8), (13, 3.4), (14, 2.4), (15, 1.2)]:
            mixed.hourly[h].uv_index = val
        title, content = renderer.render_morning_brief(mixed, DEFAULT_THRESHOLDS)
        self.assertIn("防晒(UV4)", title)
        self.assertIn("**需防晒** 11–14点", content)
        self.assertIn("另10–11点、14–15点防晒黑可打伞/涂防晒", content)

        # Peak between 2.0 and 2.9 only -> light tanning reminder
        mild_uv = make_day(uv=0.2, gust=16.0)
        for h, val in [(11, 2.2), (12, 2.6), (13, 2.3)]:
            mild_uv.hourly[h].uv_index = val
        title_m, content_m = renderer.render_morning_brief(mild_uv, DEFAULT_THRESHOLDS)
        self.assertIn("轻防晒", title_m)
        self.assertIn("防晒伤免涂", content_m)
        self.assertIn("11–14点", content_m)
        self.assertIn("可打伞", content_m)

        # Windy mild UV -> recommend sunscreen instead of umbrella
        windy_mild = make_day(uv=0.2, gust=32.0)
        windy_mild.hourly[12].uv_index = 2.5
        _, content_wm = renderer.render_morning_brief(windy_mild, DEFAULT_THRESHOLDS)
        self.assertIn("风偏大难打伞", content_wm)

    def test_cli_morning_skip_if_sent_dedup_and_partial_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            snap_file = tmp_path / "snap.json"
            cfg_file = write_test_config(tmp_path)
            b_bj = make_city_day("beijing", date_str="2026-11-30")
            b_sh = make_city_day("shanghai", date_str="2026-11-30")

            with mock.patch.object(cli, "get_local_now", return_value=make_fake_now("2026-11-30")):
                # 1. First morning run sends and persists encrypted snapshot
                with (
                    mock.patch.dict("os.environ", {"SNAPSHOT_KEY": "test-dedup-key"}, clear=False),
                    mock.patch.object(cli, "build_weather_bundle", return_value=b_bj),
                    mock.patch.object(cli, "dispatch_notification", return_value="wxpusher") as m_send,
                ):
                    rc1 = cli.main(_cli_args(cfg_file, snapshot=snap_file, flags=("--skip-if-sent", "--mask-logs")))
                self.assertEqual(rc1, 0)
                self.assertEqual(m_send.call_count, 1)
                snap_bytes_before = snap_file.read_bytes()

                # 2. Second morning run with --skip-if-sent skips fetch & notify, leaving snapshot untouched
                stdout_buf = io.StringIO()
                with (
                    mock.patch.dict("os.environ", {"SNAPSHOT_KEY": "test-dedup-key"}, clear=False),
                    mock.patch.object(cli, "build_weather_bundle") as m_fetch2,
                    mock.patch.object(cli, "dispatch_notification") as m_send2,
                    contextlib.redirect_stdout(stdout_buf),
                ):
                    rc2 = cli.main(_cli_args(cfg_file, snapshot=snap_file, flags=("--skip-if-sent", "--mask-logs")))
                self.assertEqual(rc2, 0)
                m_fetch2.assert_not_called()
                m_send2.assert_not_called()
                self.assertIn("reason=already_sent_today", stdout_buf.getvalue())
                self.assertEqual(snap_file.read_bytes(), snap_bytes_before)

                # 3. --force-push overrides --skip-if-sent
                with (
                    mock.patch.dict("os.environ", {"SNAPSHOT_KEY": "test-dedup-key"}, clear=False),
                    mock.patch.object(cli, "build_weather_bundle", return_value=b_bj),
                    mock.patch.object(cli, "dispatch_notification", return_value="wxpusher") as m_send3,
                ):
                    rc3 = cli.main(_cli_args(cfg_file, snapshot=snap_file, flags=("--skip-if-sent", "--force-push")))
                self.assertEqual(rc3, 0)
                self.assertEqual(m_send3.call_count, 1)

                # 4. Multi-location partial recovery (loc2 already sent, loc1 missing -> keep BOTH in snapshot)
                snap_file2 = tmp_path / "snap_multi.json"
                cli._save_snapshot_store(
                    snap_file2,
                    "2026-11-30",
                    {b_sh.location_hash: analyzer.build_snapshot(b_sh, DEFAULT_THRESHOLDS)},
                )
                with (
                    mock.patch.object(cli, "build_weather_bundle", return_value=b_bj) as m_fetch4,
                    mock.patch.object(cli, "dispatch_notification", return_value="wxpusher") as m_send4,
                ):
                    rc4 = cli.main(
                        _cli_args(
                            cfg_file, location="beijing,shanghai", snapshot=snap_file2, flags=("--skip-if-sent",)
                        )
                    )
                self.assertEqual(rc4, 0)
                self.assertEqual(m_fetch4.call_count, 1)
                self.assertEqual(m_send4.call_count, 1)
                merged = json.loads(snap_file2.read_text(encoding="utf-8"))["snapshots"]
                self.assertIn(b_bj.location_hash, merged)
                self.assertIn(b_sh.location_hash, merged)

    def test_multi_location_missing_active_warning_and_single_no_warning(self) -> None:
        cfg = {
            "active_location": "beijing",
            "locations": {"beijing": {"name": "北京", "lat": 39.9042, "lon": 116.4074}},
        }
        multi_env = {
            "LOCATIONS_JSON": json.dumps(
                {
                    "secret_campus": {"name": "秘密校区", "lat": 31.1, "lon": 121.2},
                    "secret_home": {"name": "秘密家里", "lat": 22.5, "lon": 114.0},
                }
            )
        }
        stderr_buf = io.StringIO()
        with contextlib.redirect_stderr(stderr_buf):
            locs = config.resolve_locations(cfg, env=multi_env)
        self.assertEqual([k for k, _ in locs], ["secret_campus"])
        warn_out = stderr_buf.getvalue()
        self.assertIn("::warning::", warn_out)
        self.assertNotIn("secret_campus", warn_out)
        self.assertNotIn("秘密校区", warn_out)

        single_env = {
            "LOCATIONS_JSON": json.dumps({"only_one": {"name": "单点", "lat": 31.1, "lon": 121.2}})
        }
        stderr_buf2 = io.StringIO()
        with contextlib.redirect_stderr(stderr_buf2):
            locs2 = config.resolve_locations(cfg, env=single_env)
        self.assertEqual([k for k, _ in locs2], ["only_one"])
        self.assertEqual(stderr_buf2.getvalue(), "")

    def test_github_output_partial_failure_force_push_and_dry_run_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            snap_file = tmp_path / "snap.json"
            cfg_file = write_test_config(tmp_path)
            b_bj = make_city_day("beijing", date_str="2026-12-01")
            b_sh = make_city_day("shanghai", date_str="2026-12-01")

            with mock.patch.object(cli, "get_local_now", return_value=make_fake_now("2026-12-01")):
                # 1. Partial failure (loc1 succeeds, loc2 fails) -> exit 1, snapshot_updated=true once
                gh_out1 = tmp_path / "gh_out1.txt"
                with (
                    mock.patch.dict("os.environ", {"GITHUB_OUTPUT": str(gh_out1)}, clear=False),
                    mock.patch.object(cli, "build_weather_bundle", side_effect=[b_bj, b_sh]),
                    mock.patch.object(cli, "dispatch_notification", side_effect=["wxpusher", RuntimeError("boom")]),
                ):
                    rc1 = cli.main(
                        _cli_args(
                            cfg_file,
                            location="beijing,shanghai",
                            snapshot=snap_file,
                            flags=("--skip-if-sent", "--mask-logs"),
                        )
                    )
                self.assertEqual(rc1, 1)
                self.assertEqual(
                    gh_out1.read_text(encoding="utf-8").splitlines(),
                    ["snapshot_updated=true", "failure_summary=stage=notify type=RuntimeError"],
                )

                # 2. Retry skips loc1 and sends loc2 -> exit 0, snapshot_updated=true once
                gh_out2 = tmp_path / "gh_out2.txt"
                with (
                    mock.patch.dict("os.environ", {"GITHUB_OUTPUT": str(gh_out2)}, clear=False),
                    mock.patch.object(cli, "build_weather_bundle", return_value=b_sh) as m_fetch2,
                    mock.patch.object(cli, "dispatch_notification", return_value="wxpusher") as m_send2,
                ):
                    rc2 = cli.main(
                        _cli_args(
                            cfg_file,
                            location="beijing,shanghai",
                            snapshot=snap_file,
                            flags=("--skip-if-sent", "--mask-logs"),
                        )
                    )
                self.assertEqual(rc2, 0)
                self.assertEqual(m_fetch2.call_count, 1)
                self.assertEqual(m_send2.call_count, 1)
                self.assertEqual(gh_out2.read_text(encoding="utf-8").splitlines(), ["snapshot_updated=true"])

                # 3. Subsequent dedup run skips both -> snapshot_updated=false
                gh_out3 = tmp_path / "gh_out3.txt"
                with (
                    mock.patch.dict("os.environ", {"GITHUB_OUTPUT": str(gh_out3)}, clear=False),
                    mock.patch.object(cli, "build_weather_bundle") as m_fetch3,
                    mock.patch.object(cli, "dispatch_notification") as m_send3,
                ):
                    rc3 = cli.main(
                        _cli_args(cfg_file, location="beijing,shanghai", snapshot=snap_file, flags=("--skip-if-sent",))
                    )
                self.assertEqual(rc3, 0)
                m_fetch3.assert_not_called()
                m_send3.assert_not_called()
                self.assertEqual(gh_out3.read_text(encoding="utf-8").splitlines(), ["snapshot_updated=false"])

                # 4. --force-push with identical weather data still refreshes snapshot -> snapshot_updated=true
                gh_out4 = tmp_path / "gh_out4.txt"
                with (
                    mock.patch.dict("os.environ", {"GITHUB_OUTPUT": str(gh_out4)}, clear=False),
                    mock.patch.object(cli, "build_weather_bundle", return_value=b_bj),
                    mock.patch.object(cli, "dispatch_notification", return_value="wxpusher") as m_send4,
                ):
                    rc4 = cli.main(
                        _cli_args(
                            cfg_file,
                            location="beijing",
                            snapshot=snap_file,
                            flags=("--skip-if-sent", "--force-push"),
                        )
                    )
                self.assertEqual(rc4, 0)
                self.assertEqual(m_send4.call_count, 1)
                self.assertEqual(gh_out4.read_text(encoding="utf-8").splitlines(), ["snapshot_updated=true"])

                # 5. --dry-run + --force-push + --skip-if-sent must NEVER send or touch snapshot
                gh_out5 = tmp_path / "gh_out5.txt"
                snap_bytes_before = snap_file.read_bytes()
                with (
                    mock.patch.dict("os.environ", {"GITHUB_OUTPUT": str(gh_out5)}, clear=False),
                    mock.patch.object(cli, "build_weather_bundle", return_value=b_bj),
                    mock.patch.object(cli, "dispatch_notification") as m_send5,
                ):
                    rc5 = cli.main(
                        _cli_args(
                            cfg_file,
                            location="beijing",
                            snapshot=snap_file,
                            flags=("--dry-run", "--force-push", "--skip-if-sent"),
                        )
                    )
                self.assertEqual(rc5, 0)
                m_send5.assert_not_called()
                self.assertEqual(snap_file.read_bytes(), snap_bytes_before)
                self.assertEqual(gh_out5.read_text(encoding="utf-8").splitlines(), ["snapshot_updated=false"])

    def test_snapshot_decrypt_and_crypto_fail_fast_with_explicit_rotation(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            snap_file = tmp_path / "snap.json"
            cfg_file = write_test_config(tmp_path, include_shanghai=False)
            b_bj = make_city_day("beijing", date_str="2026-12-01")
            cli._save_snapshot_store(
                snap_file,
                "2026-12-01",
                {b_bj.location_hash: analyzer.build_snapshot(b_bj, DEFAULT_THRESHOLDS)},
                snapshot_key="old-key",
            )
            original_bytes = snap_file.read_bytes()
            base_args = _cli_args(cfg_file, snapshot=snap_file, flags=("--skip-if-sent", "--mask-logs"))

            with mock.patch.object(cli, "get_local_now", return_value=make_fake_now("2026-12-01")):
                # 1. Wrong SNAPSHOT_KEY must fail-fast BEFORE sending and leave snapshot untouched
                stderr_buf = io.StringIO()
                with (
                    mock.patch.dict("os.environ", {"SNAPSHOT_KEY": "wrong-key"}, clear=False),
                    mock.patch.object(cli, "dispatch_notification") as m_send,
                    contextlib.redirect_stderr(stderr_buf),
                ):
                    rc = cli.main(base_args)
                self.assertEqual(rc, 1)
                m_send.assert_not_called()
                self.assertEqual(snap_file.read_bytes(), original_bytes)
                self.assertIn("stage=snapshot_load", stderr_buf.getvalue())

                # 2. Missing cryptography must fail-fast even if ALLOW_SNAPSHOT_KEY_ROTATION=true
                stderr_buf2 = io.StringIO()
                with (
                    mock.patch.dict(
                        "os.environ",
                        {"SNAPSHOT_KEY": "new-key", "ALLOW_SNAPSHOT_KEY_ROTATION": "true"},
                        clear=False,
                    ),
                    mock.patch.object(cli, "_ensure_crypto_available", side_effect=ImportError("no crypto")),
                    mock.patch.object(cli, "dispatch_notification") as m_send2,
                    contextlib.redirect_stderr(stderr_buf2),
                ):
                    rc2 = cli.main(base_args)
                self.assertEqual(rc2, 1)
                m_send2.assert_not_called()
                self.assertIn("stage=snapshot_crypto", stderr_buf2.getvalue())

                # 3. Explicit ALLOW_SNAPSHOT_KEY_ROTATION=true resets unreadable snapshot and re-encrypts with new key
                stderr_buf3 = io.StringIO()
                with (
                    mock.patch.dict(
                        "os.environ",
                        {"SNAPSHOT_KEY": "new-key", "ALLOW_SNAPSHOT_KEY_ROTATION": "true"},
                        clear=False,
                    ),
                    mock.patch.object(cli, "build_weather_bundle", return_value=b_bj),
                    mock.patch.object(cli, "dispatch_notification", return_value="wxpusher") as m_send3,
                    contextlib.redirect_stderr(stderr_buf3),
                ):
                    rc3 = cli.main(base_args)
                self.assertEqual(rc3, 0)
                self.assertEqual(m_send3.call_count, 1)
                self.assertIn("action=reset_on_rotation", stderr_buf3.getvalue())
                decrypted = cli.decrypt_snapshot_payload(snap_file.read_text(encoding="utf-8"), "new-key")
                self.assertIn(b_bj.location_hash, decrypted["snapshots"])

    def test_evaluate_running_hourly_slots_aqi_uv_no_temp(self) -> None:
        # 1. Cold weather should not block ideal slots or display temperature
        cold = make_day(temp=-2.0, feels=-5.0, aqi=45)
        for h in range(17, 23):
            cold.hourly[h].uv_index = 0.0
        out_cold = analyzer.evaluate_running(cold, DEFAULT_THRESHOLDS)
        self.assertEqual(out_cold, "17:20日落，**17–23点适宜**（AQI 45优，UV 0）")
        self.assertNotIn("体感", out_cold)
        self.assertNotIn("℃", out_cold)

        # 2. High UV at 17:00 and high AQI at 18:00 -> recommend 19-23 ideal slot
        mixed = make_day(aqi=65)
        for h in range(17, 23):
            mixed.hourly[h].uv_index = 0.0
        mixed.hourly[17].uv_index = 3.2
        mixed.hourly[18].cn_aqi = 125
        mixed.hourly[19].cn_aqi = 72
        mixed.hourly[20].cn_aqi = 88
        mixed.hourly[21].cn_aqi = 75
        mixed.hourly[22].cn_aqi = 70
        out_mixed = analyzer.evaluate_running(mixed, DEFAULT_THRESHOLDS)
        self.assertEqual(out_mixed, "17:20日落，**19–23点适宜**（AQI 70~88良，UV 0）")

        # 3. No ideal hours, but 20-23 has light pollution (115) while 17-19 is bad (165) -> 20-23可跑
        caution_day = make_day(aqi=115)
        for h in range(17, 23):
            caution_day.hourly[h].uv_index = 0.0
        for h in range(17, 20):
            caution_day.hourly[h].cn_aqi = 165
        out_caution = analyzer.evaluate_running(caution_day, DEFAULT_THRESHOLDS)
        self.assertEqual(out_caution, "17:20日落，**20–23点可跑**（注意：AQI 115轻度污染，UV 0）")

        # 4. All evening hours > 150 AQI -> 不建议
        bad_aqi = make_day(aqi=170)
        bad_aqi.hourly[17].cn_aqi = 160
        bad_aqi.hourly[22].cn_aqi = 185
        out_bad = analyzer.evaluate_running(bad_aqi, DEFAULT_THRESHOLDS)
        self.assertEqual(out_bad, "17:20日落，**不建议**（AQI 160~185中度污染）")

        # 5. All evening hours rainy -> 不建议(全程有雨)
        rainy = make_day(rain_prob=80, rain_mm=1.2, aqi=40)
        out_rain = analyzer.evaluate_running(rainy, DEFAULT_THRESHOLDS)
        self.assertEqual(out_rain, "17:20日落，**不建议**（全程有雨）")

    def test_workflow_defaults_and_pip_cache(self) -> None:
        import yaml

        wf_path = Path(__file__).resolve().parent.parent / ".github" / "workflows" / "weather.yml"
        wf = yaml.safe_load(wf_path.read_text(encoding="utf-8"))
        # PyYAML parses bare `on` key as boolean True
        on_cfg = wf.get("on", wf.get(True))
        inputs = on_cfg["workflow_dispatch"]["inputs"]
        self.assertEqual(inputs["mode"]["default"], "auto")
        self.assertIs(inputs["skip_if_sent"]["default"], True)
        setup_step = next(s for s in wf["jobs"]["brief"]["steps"] if s.get("name") == "Setup Python")
        self.assertEqual(setup_step["with"]["cache"], "pip")
        self.assertEqual(setup_step["with"]["cache-dependency-path"], "requirements-jwt.txt")
        notify_step = next(s for s in wf["jobs"]["brief"]["steps"] if s.get("name") == "Notify on failure (sanitized)")
        self.assertEqual(notify_step["env"]["FAILURE_SUMMARY"], "${{ steps.run_brief.outputs.failure_summary }}")
        self.assertIn("--failure-summary", notify_step["run"])

    def test_network_error_classification_retry_after_and_post_timeout_retry(self) -> None:
        self.assertEqual(utils.classify_network_error(urllib.error.URLError(TimeoutError("timed out"))), "timeout")
        self.assertEqual(utils.classify_network_error(urllib.error.URLError(ssl.SSLError("EOF"))), "ssl")
        self.assertEqual(utils.classify_network_error(urllib.error.URLError(socket.gaierror("fail"))), "dns")
        self.assertEqual(utils.classify_network_error(ConnectionResetError("reset")), "conn")
        self.assertEqual(utils.classify_network_error(RuntimeError("HTTP 503 Service Unavailable")), "http_503")
        self.assertEqual(utils.classify_network_error(ValueError("bad")), "other")

        err_429 = urllib.error.HTTPError(
            "https://example.com",
            429,
            "Too Many Requests",
            {"Retry-After": "99"},
            io.BytesIO(b"{}"),
        )
        with (
            mock.patch("urllib.request.urlopen", side_effect=[err_429, _FakeHTTPResponse()]),
            mock.patch("time.sleep") as m_sleep,
        ):
            data = utils.http_get_json("https://example.com", retries=3, backoff_base=3.0)
        self.assertEqual(data, {"ok": True})
        m_sleep.assert_called_once_with(30.0)

        with (
            mock.patch("urllib.request.urlopen", side_effect=[TimeoutError("slow"), _FakeHTTPResponse()]) as m_post,
            mock.patch("time.sleep") as m_post_sleep,
        ):
            post_data = utils.http_post_json("https://example.com", {"a": 1}, retries=2, backoff_base=0.01)
        self.assertEqual(post_data, {"ok": True})
        self.assertEqual(m_post.call_count, 2)
        self.assertEqual(m_post_sleep.call_count, 1)

    def test_open_meteo_failure_falls_back_to_qweather_and_raises_if_unavailable(self) -> None:
        qw_hours = {
            h: {
                "temp": 14.0,
                "weather_text": "多云",
                "wind_speed": 10.0,
                "wind_gust": 18.0,
                "rain_prob": 10,
                "rain_mm": 0.0,
                "humidity": 52,
            }
            for h in range(8, 24)
        }
        stderr_buf = io.StringIO()
        with (
            mock.patch.object(
                providers,
                "fetch_open_meteo",
                side_effect=urllib.error.URLError(TimeoutError("timed out")),
            ),
            mock.patch.object(providers, "resolve_qweather_auth", return_value=("apikey", {"X-QW-Api-Key": "k"})),
            mock.patch.object(providers, "fetch_qweather_overlay", return_value=(qw_hours, [], (55, "良"))),
            contextlib.redirect_stderr(stderr_buf),
        ):
            bundle = providers.build_weather_bundle(
                location_key="beijing",
                loc_cfg={"name": "北京", "lat": 39.9042, "lon": 116.4074},
                tz_name="Asia/Shanghai",
                target_date="2026-12-04",
                qweather_host="private.qweatherapi.com",
                qweather_api_key="dummy",
                mask_logs=True,
            )
        self.assertEqual(bundle.source_code, "qweather-fallback")
        self.assertEqual(bundle.source_label, "和风(API Key·兜底/缺UV)")
        self.assertEqual(len(bundle.hourly), 16)
        self.assertEqual(bundle.current_aqi, 55)
        self.assertIn(
            "source=open-meteo stage=forecast fallback=qweather error=URLError reason=timeout",
            stderr_buf.getvalue(),
        )
        self.assertNotIn("private.qweatherapi.com", stderr_buf.getvalue())
        title, content = renderer.render_morning_brief(bundle, DEFAULT_THRESHOLDS)
        self.assertIn("北京", title)
        self.assertIn("和风(API Key·兜底/缺UV)", content)

        # Without QWeather configured, Open-Meteo error must still propagate
        with mock.patch.object(
            providers,
            "fetch_open_meteo",
            side_effect=urllib.error.URLError(TimeoutError("timed out")),
        ):
            with self.assertRaises(urllib.error.URLError):
                providers.build_weather_bundle(
                    location_key="beijing",
                    loc_cfg={"name": "北京", "lat": 39.9042, "lon": 116.4074},
                    tz_name="Asia/Shanghai",
                    target_date="2026-12-04",
                    mask_logs=True,
                )

        # If BOTH Open-Meteo and QWeather fail, original Open-Meteo error propagates
        with (
            mock.patch.object(
                providers,
                "fetch_open_meteo",
                side_effect=urllib.error.URLError(TimeoutError("timed out")),
            ),
            mock.patch.object(providers, "resolve_qweather_auth", return_value=("apikey", {"X-QW-Api-Key": "k"})),
            mock.patch.object(providers, "fetch_qweather_overlay", side_effect=RuntimeError("HTTP 503")),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            with self.assertRaises(urllib.error.URLError):
                providers.build_weather_bundle(
                    location_key="beijing",
                    loc_cfg={"name": "北京", "lat": 39.9042, "lon": 116.4074},
                    tz_name="Asia/Shanghai",
                    target_date="2026-12-04",
                    qweather_host="private.qweatherapi.com",
                    qweather_api_key="dummy",
                    mask_logs=True,
                )

    def test_failure_summary_output_and_alert_sanitization(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            cfg_file = write_test_config(tmp_path, include_shanghai=False)
            gh_out = tmp_path / "gh_out.txt"
            stderr_buf = io.StringIO()
            with (
                mock.patch.dict("os.environ", {"GITHUB_OUTPUT": str(gh_out)}, clear=False),
                mock.patch.object(
                    cli,
                    "build_weather_bundle",
                    side_effect=urllib.error.URLError(TimeoutError("timed out")),
                ),
                contextlib.redirect_stderr(stderr_buf),
            ):
                rc = cli.main(_cli_args(cfg_file, mode="noon", flags=("--mask-logs",)))
            self.assertEqual(rc, 1)
            self.assertIn("stage=fetch type=URLError reason=timeout", stderr_buf.getvalue())
            self.assertIn(
                "failure_summary=stage=fetch type=URLError reason=timeout",
                gh_out.read_text(encoding="utf-8").splitlines(),
            )

        with mock.patch.object(notifiers, "dispatch_notification", return_value="wxpusher") as m_disp:
            notifiers.send_failure_alert(
                run_url="https://github.com/example/repo/actions/runs/1",
                mode="noon",
                failure_summary="stage=fetch type=URLError reason=timeout",
                env={"WXPUSHER_APP_TOKEN": "AT_1", "WXPUSHER_UID": "UID_1"},
            )
            self.assertIn("诊断：`stage=fetch type=URLError reason=timeout`", m_disp.call_args.args[1])

        with mock.patch.object(notifiers, "dispatch_notification", return_value="wxpusher") as m_disp2:
            notifiers.send_failure_alert(
                run_url="https://github.com/example/repo/actions/runs/1",
                mode="noon",
                failure_summary="https://secret.example.com?lat=39.9\ninjected",
                env={"WXPUSHER_APP_TOKEN": "AT_1", "WXPUSHER_UID": "UID_1"},
            )
            self.assertNotIn("secret.example.com", m_disp2.call_args.args[1])
            self.assertNotIn("诊断：", m_disp2.call_args.args[1])

    def test_qweather_weatheralert_v1_parsing_and_v7_fallback(self) -> None:
        from weather_brief.providers import qweather as qw_mod

        hourly_ok = {
            "code": "200",
            "hourly": [
                {
                    "fxTime": "2026-12-04T12:00+08:00",
                    "temp": "15",
                    "text": "多云",
                    "windSpeed": "12",
                    "pop": "10",
                    "precip": "0.0",
                    "humidity": "50",
                }
            ],
        }
        alert_v1_ok = {
            "metadata": {"zeroResult": False},
            "alerts": [
                {
                    "id": "alert-001",
                    "eventType": {"name": "大风", "code": "1006"},
                    "severity": "moderate",
                    "headline": "北京市气象台发布大风黄色预警",
                    "description": "预计下午阵风7级",
                }
            ],
        }
        aq_v1_ok = {"indexes": [{"code": "cn-mee", "aqi": 48, "category": "优"}]}

        with mock.patch.object(qw_mod, "http_get_json", side_effect=[hourly_ok, alert_v1_ok, aq_v1_ok]) as m_get:
            overlay, warns, aqi_pair = qw_mod.fetch_qweather_overlay(
                "demo.qweatherapi.com",
                {"Authorization": "Bearer tok"},
                39.9042,
                116.4074,
                "2026-12-04",
                mask_logs=True,
            )
        self.assertIn(12, overlay)
        self.assertEqual(len(warns), 1)
        self.assertEqual(warns[0].id, "alert-001")
        self.assertEqual(warns[0].title, "北京市气象台发布大风黄色预警")
        self.assertEqual(warns[0].type_name, "大风")
        self.assertEqual(aqi_pair, (48, "优"))
        self.assertIn("/weatheralert/v1/current/39.90/116.41", m_get.call_args_list[1].args[0])

        warn_v7_ok = {
            "code": "200",
            "warning": [{"id": "w-old", "title": "寒潮蓝色预警", "level": "Blue", "typeName": "寒潮", "text": "..."}],
        }
        with mock.patch.object(
            qw_mod,
            "http_get_json",
            side_effect=[hourly_ok, RuntimeError("HTTP 404"), warn_v7_ok, aq_v1_ok],
        ):
            _, warns_fb, _ = qw_mod.fetch_qweather_overlay(
                "demo.qweatherapi.com",
                {"Authorization": "Bearer tok"},
                39.9042,
                116.4074,
                "2026-12-04",
                mask_logs=True,
            )
        self.assertEqual(len(warns_fb), 1)
        self.assertEqual(warns_fb[0].title, "寒潮蓝色预警")

        # v7 fallback returning non-200/204 business code must emit warning instead of silent drop
        stderr_buf = io.StringIO()
        with (
            mock.patch.object(
                qw_mod,
                "http_get_json",
                side_effect=[hourly_ok, RuntimeError("HTTP 404"), {"code": "403"}, RuntimeError("HTTP 404"), {"code": "403"}],
            ),
            contextlib.redirect_stderr(stderr_buf),
        ):
            _, warns_err, aqi_err = qw_mod.fetch_qweather_overlay(
                "demo.qweatherapi.com",
                {"Authorization": "Bearer tok"},
                39.9042,
                116.4074,
                "2026-12-04",
                mask_logs=True,
            )
        self.assertEqual(warns_err, [])
        self.assertEqual(aqi_err, (None, None))
        self.assertIn("source=qweather stage=warning error=RuntimeError", stderr_buf.getvalue())
        self.assertIn("source=qweather stage=air_quality error=RuntimeError", stderr_buf.getvalue())

    def test_open_meteo_fetch_parsing_cams_uv_aq_degradation_and_strict_types(self) -> None:
        forecast_ok = {
            "daily": {
                "time": ["2026-12-03", "2026-12-04"],
                "sunrise": ["2026-12-03T07:18", "2026-12-04T07:19"],
                "sunset": ["2026-12-03T16:50", "2026-12-04T16:49"],
            },
            "hourly": {
                "time": ["2026-12-03T12:00", "2026-12-04T12:00", "2026-12-05T12:00"],
                "temperature_2m": [10.0, 12.4, 8.0],
                "apparent_temperature": [8.5, None, 6.0],
                "relative_humidity_2m": [45, 105, None],
                "precipitation_probability": [0, 35, 60],
                "precipitation": [0.0, 0.2, 2.0],
                "weather_code": [0, 61, 3],
                "cloud_cover": [10, 20, 80],
                "wind_speed_10m": [8.0, 14.0, 10.0],
                "wind_gusts_10m": [12.0, 10.0, 22.0],
                "uv_index": [2.0, 2.1, 1.0],
                "uv_index_clear_sky": [2.0, 2.1, 1.0],
            },
        }
        aq_ok = {
            "hourly": {
                "time": ["2026-12-04T12:00"],
                "pm2_5": [35.0],
                "uv_index": [3.6],
                "uv_index_clear_sky": [3.6],
            }
        }
        with mock.patch.object(open_meteo_mod, "http_get_json", side_effect=[forecast_ok, aq_ok]):
            today, yest, tom, sunrise, sunset = open_meteo_mod.fetch_open_meteo(
                39.9042, 116.4074, "Asia/Shanghai", "2026-12-04", mask_logs=True
            )
        self.assertEqual((sunrise, sunset), ("07:19", "16:49"))
        self.assertIn(12, yest)
        self.assertIn(12, tom)
        pt = today[12]
        self.assertEqual(pt.feels_like, 12.4)
        self.assertEqual(pt.humidity, 100)
        self.assertEqual(pt.wind_gust, 14.0)
        self.assertEqual(pt.uv_index, 3.6)
        self.assertEqual(pt.cn_aqi, 50)

        # Air-quality failure degrades cleanly with masked warning
        stderr_buf = io.StringIO()
        with (
            mock.patch.object(
                open_meteo_mod,
                "http_get_json",
                side_effect=[forecast_ok, urllib.error.URLError(TimeoutError("timed out"))],
            ),
            contextlib.redirect_stderr(stderr_buf),
        ):
            today_no_aq, _, _, _, _ = open_meteo_mod.fetch_open_meteo(
                39.9042, 116.4074, "Asia/Shanghai", "2026-12-04", mask_logs=True
            )
        self.assertIsNone(today_no_aq[12].pm25)
        self.assertEqual(today_no_aq[12].uv_index, 2.1)
        self.assertIn("source=open-meteo stage=air_quality error=URLError reason=timeout", stderr_buf.getvalue())

        # Malformed non-null primary numeric value must still raise ValueError to trigger QWeather fallback
        bad_forecast = {
            "daily": forecast_ok["daily"],
            "hourly": {**forecast_ok["hourly"], "temperature_2m": [10.0, "N/A", 8.0]},
        }
        with mock.patch.object(open_meteo_mod, "http_get_json", side_effect=[bad_forecast, aq_ok]):
            with self.assertRaises(ValueError):
                open_meteo_mod.fetch_open_meteo(39.9042, 116.4074, "Asia/Shanghai", "2026-12-04")

    def test_qweather_overlay_merge_feels_delta_and_gust_invariant(self) -> None:
        base_day = make_city_day("beijing", date_str="2026-12-04", temp=10.0, feels=8.0, wind=10.0, gust=16.0)
        om_pts = {p.hour: p for p in base_day.hourly}
        qw_patch = {
            12: {
                "temp": 13.0,
                "weather_text": "小雨",
                "wind_speed": 22.0,
                "wind_gust": 18.0,
                "rain_prob": 75,
                "rain_mm": 1.2,
                "humidity": 68,
            }
        }
        with (
            mock.patch.object(providers, "fetch_open_meteo", return_value=(om_pts, {}, {}, "07:19", "16:49")),
            mock.patch.object(providers, "resolve_qweather_auth", return_value=("jwt", {"Authorization": "Bearer t"})),
            mock.patch.object(providers, "fetch_qweather_overlay", return_value=(qw_patch, [], (62, "良"))),
        ):
            bundle = providers.build_weather_bundle(
                location_key="beijing",
                loc_cfg={"name": "北京", "lat": 39.9042, "lon": 116.4074},
                tz_name="Asia/Shanghai",
                target_date="2026-12-04",
                qweather_host="demo.qweatherapi.com",
                qweather_project_id="P",
                qweather_key_id="K",
                qweather_private_key="PEM",
            )
        self.assertEqual(bundle.source_code, "qweather+open-meteo")
        pt12 = next(p for p in bundle.hourly if p.hour == 12)
        self.assertEqual(pt12.temp, 13.0)
        self.assertEqual(pt12.feels_like, 11.0)
        self.assertEqual(pt12.wind_speed, 22.0)
        self.assertEqual(pt12.wind_gust, 22.0)

    def test_cli_noon_skip_and_force_push_flow(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp_path = Path(tmpdir)
            snap_file = tmp_path / "snap.json"
            cfg_file = write_test_config(tmp_path, include_shanghai=False)
            morning = make_city_day("beijing", date_str="2026-12-04", rain_prob=10, gust=18.0, uv=1.5, feels=15.0)
            cli._save_snapshot_store(
                snap_file,
                "2026-12-04",
                {morning.location_hash: analyzer.build_snapshot(morning, DEFAULT_THRESHOLDS)},
            )

            with mock.patch.object(cli, "get_local_now", return_value=make_fake_now("2026-12-04", hour=12)):
                stdout_skip = io.StringIO()
                with (
                    mock.patch.object(cli, "build_weather_bundle", return_value=morning),
                    mock.patch.object(cli, "dispatch_notification") as m_skip,
                    contextlib.redirect_stdout(stdout_skip),
                ):
                    rc_skip = cli.main(
                        _cli_args(cfg_file, mode="noon", snapshot=snap_file, flags=("--mask-logs",))
                    )
                self.assertEqual(rc_skip, 0)
                m_skip.assert_not_called()
                self.assertIn("reason=no_significant_change", stdout_skip.getvalue())

                stdout_force = io.StringIO()
                with (
                    mock.patch.object(cli, "build_weather_bundle", return_value=morning),
                    mock.patch.object(cli, "dispatch_notification", return_value="wxpusher") as m_force,
                    contextlib.redirect_stdout(stdout_force),
                ):
                    rc_force = cli.main(
                        _cli_args(cfg_file, mode="noon", snapshot=snap_file, flags=("--force-push", "--mask-logs"))
                    )
                self.assertEqual(rc_force, 0)
                m_force.assert_called_once()
                self.assertIn("push=sent forced=true", stdout_force.getvalue())


if __name__ == "__main__":
    unittest.main()
