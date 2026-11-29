"""Core data models for weather-brief."""

from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class HourlyPoint:
    hour: int
    date_str: str
    temp: float
    feels_like: float
    weather_text: str
    wind_speed: float
    wind_gust: float
    uv_index: float
    rain_prob: int
    rain_mm: float
    humidity: int | None = None
    pm25: float | None = None
    cn_aqi: int | None = None


@dataclass
class WarningItem:
    id: str
    title: str
    level: str
    type_name: str
    text: str


@dataclass
class WeatherBundle:
    location_key: str
    location_name: str
    location_hash: str
    date_str: str
    hourly: list[HourlyPoint]
    yesterday_hourly: list[HourlyPoint] = field(default_factory=list)
    tomorrow_hourly: list[HourlyPoint] = field(default_factory=list)
    sunrise: str | None = None
    sunset: str | None = None
    warnings: list[WarningItem] = field(default_factory=list)
    current_aqi: int | None = None
    current_aqi_category: str | None = None
    source_label: str = "Open-Meteo"
    source_code: str = "open-meteo"
    qweather_auth: str = "none"
    qweather_used: bool = False
    qweather_error: str | None = None
