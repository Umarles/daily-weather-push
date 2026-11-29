import base64
import json
import unittest

import weather_brief as wb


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
    aqi: int = 45,
    location_key: str = "beijing",
    location_name: str = "北京",
    lat: float = 39.9042,
    lon: float = 116.4074,
    warnings: list[wb.WarningItem] | None = None,
) -> wb.WeatherBundle:
    hourly = [
        wb.HourlyPoint(
            hour=h,
            date_str="2026-11-29",
            temp=temp,
            feels_like=feels,
            weather_text="晴" if rain_prob < 40 else "小雨",
            wind_speed=wind,
            wind_gust=gust,
            uv_index=uv if 10 <= h <= 15 else 0.2,
            rain_prob=rain_prob,
            rain_mm=rain_mm,
            pm25=20.0,
            cn_aqi=aqi,
        )
        for h in range(24)
    ]
    return wb.WeatherBundle(
        location_key=location_key,
        location_name=location_name,
        location_hash=wb.compute_location_hash(location_key, lat, lon),
        date_str="2026-11-29",
        hourly=hourly,
        warnings=warnings or [],
        current_aqi=aqi,
        current_aqi_category=wb.aqi_category(aqi),
        source_label="Open-Meteo",
    )


DEFAULT_THRESHOLDS = {
    "day_start_hour": 8,
    "day_end_hour": 23,
    "afternoon_start_hour": 12,
    "rain_prob_min": 40,
    "rain_mm_min": 0.1,
    "gust_umbrella_warn": 29,
    "gust_severe": 39,
    "uv_sunscreen_min": 3.0,
    "temp_swing_layer_warn": 10.0,
    "run_start_hour": 17,
    "run_end_hour": 22,
    "run_aqi_good": 100,
    "run_aqi_bad": 150,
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
        self.assertEqual(wb.beaufort_level(19), 3)
        self.assertEqual(wb.beaufort_level(20), 4)
        self.assertEqual(wb.beaufort_level(28), 4)
        self.assertEqual(wb.beaufort_level(29), 5)
        self.assertEqual(wb.beaufort_level(38), 5)
        self.assertEqual(wb.beaufort_level(39), 6)

    def test_pm25_to_cn_aqi(self) -> None:
        self.assertEqual(wb.pm25_to_cn_aqi(0), 0)
        self.assertEqual(wb.pm25_to_cn_aqi(35), 50)
        self.assertEqual(wb.pm25_to_cn_aqi(75), 100)
        self.assertEqual(wb.pm25_to_cn_aqi(115), 150)

    def test_hour_ranges(self) -> None:
        self.assertEqual(wb.format_hour_ranges([10, 11, 12, 14]), "10:00–13:00、14:00–15:00")
        self.assertEqual(wb.format_hour_ranges([]), "无")

    def test_morning_brief_uv_and_gust(self) -> None:
        bundle = make_day(uv=4.2, gust=31.0, rain_prob=10)
        title, content = wb.render_morning_brief(bundle, DEFAULT_THRESHOLDS)
        self.assertIn("无雨", title)
        self.assertIn("防晒(UV4)", title)
        self.assertIn("10:00–16:00 UVI ≥ 3", content)
        self.assertIn("风口慎撑伞", content)

    def test_noon_diff_skips_when_stable(self) -> None:
        morning = make_day(rain_prob=10, gust=20, uv=2.2, feels=15)
        snap = wb.build_snapshot(morning, DEFAULT_THRESHOLDS)
        self.assertNotIn("location_name", snap)
        noon_same = make_day(rain_prob=15, gust=22, uv=2.5, feels=14)
        should_push, reasons, _ = wb.compare_noon_snapshot(snap, noon_same, DEFAULT_THRESHOLDS)
        self.assertFalse(should_push)
        self.assertEqual(reasons, [])

    def test_noon_diff_triggers_on_all_five_changes(self) -> None:
        morning = make_day(rain_prob=10, gust=20, uv=2.0, feels=16)
        snap = wb.build_snapshot(morning, DEFAULT_THRESHOLDS)

        noon_rain = make_day(rain_prob=55, rain_mm=1.2, gust=20, uv=2.0, feels=16)
        ok, reasons, _ = wb.compare_noon_snapshot(snap, noon_rain, DEFAULT_THRESHOLDS)
        self.assertTrue(ok)
        self.assertTrue(any("降雨" in r for r in reasons))

        noon_gust = make_day(rain_prob=10, gust=32, uv=2.0, feels=16)
        ok, reasons, _ = wb.compare_noon_snapshot(snap, noon_gust, DEFAULT_THRESHOLDS)
        self.assertTrue(ok)
        self.assertTrue(any("阵风" in r for r in reasons))

        noon_uv = make_day(rain_prob=10, gust=20, uv=3.8, feels=16)
        ok, reasons, _ = wb.compare_noon_snapshot(snap, noon_uv, DEFAULT_THRESHOLDS)
        self.assertTrue(ok)
        self.assertTrue(any("紫外线" in r for r in reasons))

        noon_cold = make_day(rain_prob=10, gust=20, uv=2.0, feels=11)
        ok, reasons, _ = wb.compare_noon_snapshot(snap, noon_cold, DEFAULT_THRESHOLDS)
        self.assertTrue(ok)
        self.assertTrue(any("转冷" in r for r in reasons))

        noon_warn = make_day(
            rain_prob=10,
            gust=20,
            uv=2.0,
            feels=16,
            warnings=[wb.WarningItem("w1", "北京市气象台发布大风蓝色预警", "Blue", "大风", "...")],
        )
        ok, reasons, _ = wb.compare_noon_snapshot(snap, noon_warn, DEFAULT_THRESHOLDS)
        self.assertTrue(ok)
        self.assertTrue(any("官方预警" in r for r in reasons))

    def test_noon_diff_ignores_mismatched_location_snapshot(self) -> None:
        morning_bj = make_day(location_key="beijing", location_name="北京", lat=39.9042, lon=116.4074, feels=25)
        snap_bj = wb.build_snapshot(morning_bj, DEFAULT_THRESHOLDS)
        noon_sh = make_day(location_key="shanghai", location_name="上海", lat=31.2304, lon=121.4737, feels=15)
        # Should NOT report a 10C cooling because snapshot belongs to another location
        ok, reasons, _ = wb.compare_noon_snapshot(snap_bj, noon_sh, DEFAULT_THRESHOLDS)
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
        ).decode("utf-8")

        # Also test single-line \n-escaped secret format
        escaped_pem = pem.replace("\n", "\\n")
        token = wb.generate_qweather_jwt("PROJ123", "KID456", escaped_pem, now_ts=1795920000)
        parts = token.split(".")
        self.assertEqual(len(parts), 3)

        header = json.loads(_b64url_decode(parts[0]).decode("utf-8"))
        payload = json.loads(_b64url_decode(parts[1]).decode("utf-8"))
        sig = _b64url_decode(parts[2])

        self.assertEqual(header, {"alg": "EdDSA", "kid": "KID456"})
        self.assertEqual(payload, {"sub": "PROJ123", "iat": 1795919970, "exp": 1795920900})
        # Raises InvalidSignature if verification fails
        pub.verify(sig, f"{parts[0]}.{parts[1]}".encode("ascii"))

        auth_type, headers = wb.resolve_qweather_auth(
            "demo.qweatherapi.com", "PROJ123", "KID456", pem, "LEGACY_KEY"
        )
        self.assertEqual(auth_type, "jwt")
        self.assertTrue(headers["Authorization"].startswith("Bearer "))

    def test_location_secret_resolution(self) -> None:
        cfg = {
            "active_location": "beijing",
            "locations": {"beijing": {"name": "北京", "lat": 39.9042, "lon": 116.4074}},
        }
        # 1. LOCATIONS_JSON secret overrides config and picks first secret key when ACTIVE_LOCATION empty
        env = {
            "LOCATIONS_JSON": json.dumps(
                {
                    "spot_a": {"name": "测试点A", "lat": 31.1, "lon": 121.2},
                    "spot_b": {"name": "测试点B", "lat": 22.5, "lon": 114.0},
                }
            )
        }
        k, loc = wb.resolve_location(cfg, env=env)
        self.assertEqual(k, "spot_a")
        self.assertEqual(loc["name"], "测试点A")

        # 2. ACTIVE_LOCATION selects spot_b
        env["ACTIVE_LOCATION"] = "spot_b"
        k, loc = wb.resolve_location(cfg, env=env)
        self.assertEqual(k, "spot_b")
        self.assertEqual(loc["name"], "测试点B")

        # 3. Direct single-location env vars take top precedence
        env2 = {"LOCATION_NAME": "单点", "LOCATION_LAT": "30.1234", "LOCATION_LON": "120.5678"}
        k, loc = wb.resolve_location(cfg, env=env2)
        self.assertEqual(k, "custom")
        self.assertAlmostEqual(loc["lat"], 30.1234)

    def test_sanitize_log_text(self) -> None:
        msg = "HTTP error at https://demo.qweatherapi.com/v7/weather/24h?location=116.41,39.90 (lat=39.9042)"
        redacted = wb.sanitize_log_text(msg, mask_logs=True)
        self.assertNotIn("demo.qweatherapi.com", redacted)
        self.assertNotIn("116.41", redacted)
        self.assertNotIn("39.9042", redacted)

    def test_no_negative_zero_display(self) -> None:
        bundle = make_day(temp=-0.2, feels=-0.3)
        title, content = wb.render_morning_brief(bundle, DEFAULT_THRESHOLDS)
        self.assertNotIn("-0", title)
        self.assertNotIn("-0", content)

    def test_notify_channel_resolution_and_html(self) -> None:
        self.assertEqual(
            wb.resolve_notify_channel(
                {"PUSHPLUS_TOKEN": "p1", "WXPUSHER_APP_TOKEN": "AT_1", "WXPUSHER_UID": "UID_1"}
            ),
            "wxpusher",
        )
        self.assertEqual(
            wb.resolve_notify_channel({"PUSHPLUS_TOKEN": "p1", "SMTP_USER": "a@qq.com", "SMTP_PASS": "secret"}),
            "email",
        )
        self.assertEqual(wb.resolve_notify_channel({"PUSHPLUS_TOKEN": "p1"}), "pushplus")
        self.assertEqual(wb.infer_smtp_host("demo@qq.com"), "smtp.qq.com")
        self.assertEqual(wb.infer_smtp_host("demo@163.com"), "smtp.163.com")
        html_out = wb.markdown_to_email_html("### 标题\n- **防晒**：需要\n| 时段 | UV |\n| :--- | :--- |\n| 午 | 4.0 |")
        self.assertIn("<strong>防晒</strong>", html_out)
        self.assertIn("<table", html_out)

    def test_uv_cloud_adjustment_and_table_range(self) -> None:
        # Clear sky: no reduction
        self.assertEqual(wb.adjust_uv_for_clouds(3.7, 3.7, 0), 3.7)
        # Overcast where upstream missed local clouds: attenuated conservatively
        self.assertEqual(wb.adjust_uv_for_clouds(4.0, 4.0, 100), 1.8)
        # Overcast where upstream already attenuated: keep upstream value
        self.assertEqual(wb.adjust_uv_for_clouds(2.1, 4.0, 90), 2.1)

        bundle = make_day(uv=3.6)
        bundle.hourly[16].uv_index = 0.4
        _, content = wb.render_morning_brief(bundle, DEFAULT_THRESHOLDS)
        self.assertIn("0.4–3.6", content)


if __name__ == "__main__":
    unittest.main()
