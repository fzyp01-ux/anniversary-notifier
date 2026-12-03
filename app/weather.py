"""Weather via the QWeather (和风天气) API.

Feeds two features: a daily weather digest appended to / sent alongside the reminders, and the
QQ bot's "天气" query. Free-tier friendly: one now + one 3-day call, cached for ten minutes.
"""

from __future__ import annotations

import logging
import time
from typing import Any

import requests

logger = logging.getLogger(__name__)

REQUEST_TIMEOUT = 10
WEATHER_CACHE_SECONDS = 600.0
# Geo lookups are a separate QWeather service; the per-account API Host only serves weather data.
GEO_HOST = "geoapi.qweather.com"

# city name -> (LocationID, display name); locations never change, so this cache just grows a little
_geo_cache: dict[str, tuple[str, str]] = {}
_block_cache: dict[tuple[str, str, str], tuple[float, str]] = {}  # (host, key, location) -> (deadline, text)


class WeatherError(RuntimeError):
    """Raised when the QWeather API cannot be reached or answers with an error."""


def _cfg_text(cfg: dict[str, Any], key: str) -> str:
    return str(cfg.get(key) or "").strip()


def _base_url(cfg: dict[str, Any]) -> str:
    host = _cfg_text(cfg, "api_host")
    if not host:
        raise WeatherError("和风天气未配置 API Host（控制台 → 设置 → 开发者信息里的专属 API Host）。")
    host = host.removeprefix("https://").removeprefix("http://").strip("/")
    return f"https://{host}"


def _request(cfg: dict[str, Any], path: str, params: dict[str, str]) -> dict[str, Any]:
    api_key = _cfg_text(cfg, "api_key")
    if not api_key:
        raise WeatherError("和风天气未配置 API Key。")
    resp = requests.get(
        f"{_base_url(cfg)}{path}",
        params=params,
        headers={"X-QW-Api-Key": api_key},
        timeout=REQUEST_TIMEOUT,
    )
    try:
        data = resp.json()
    except ValueError:
        raise WeatherError(f"和风天气返回了无法解析的内容：HTTP {resp.status_code} {resp.text[:120]}") from None
    if str(data.get("code", resp.status_code)) != "200":
        raise WeatherError(f"和风天气错误 {data.get('code', resp.status_code)}：{data.get('message') or resp.text[:120]}")
    return data


def _looks_like_id_or_coords(location: str) -> bool:
    digits = location.replace(",", "").replace(".", "").replace("-", "")
    return digits.isdigit() and ("," in location or len(location) <= 12)


def _geo_lookup(cfg: dict[str, Any], path: str, params: dict[str, str]) -> list[dict[str, Any]]:
    """Query the separate GeoAPI service (city / place search) with the account's key."""
    api_key = _cfg_text(cfg, "api_key")
    if not api_key:
        raise WeatherError("和风天气未配置 API Key。")
    resp = requests.get(
        f"https://{GEO_HOST}{path}",
        params=params,
        headers={"X-QW-Api-Key": api_key},
        timeout=REQUEST_TIMEOUT,
    )
    try:
        data = resp.json()
    except ValueError:
        raise WeatherError(f"和风天气城市查询返回了无法解析的内容：HTTP {resp.status_code}") from None
    if str(data.get("code", resp.status_code)) != "200":
        raise WeatherError(f"和风天气城市查询错误 {data.get('code', resp.status_code)}：{data.get('message') or ''}")
    return data.get("location") or []


def _parse_admin_parts(raw: str) -> tuple[str, str, str]:
    """Split a Chinese address-like string into (city, district, town), e.g.
    “某某省某某市某某区某某镇” -> (“某某市”, “某某区”, “某某镇”)."""
    parts: list[str] = []
    current = ""
    i = 0
    while i < len(raw):
        if raw.startswith("街道", i):
            current += "街道"
            parts.append(current)
            current = ""
            i += 2
            continue
        ch = raw[i]
        current += ch
        if ch in "省市县区镇旗盟":  # 州 deliberately excluded: 惠州/苏州 themselves end in 州
            parts.append(current)
            current = ""
        i += 1
    if current:
        parts.append(current)

    city = district = town = ""
    for part in parts:
        if part.endswith("省"):
            continue  # province context only confuses the search
        if part.endswith(("镇", "街道")) and not town:
            town = part
        elif part.endswith(("区", "县", "旗", "盟")) and not district:
            district = part
        elif part.endswith("市") and not city:
            city = part
    if not (city or district or town):
        city = raw
    return city, district, town


def resolve_location(cfg: dict[str, Any]) -> tuple[str, str]:
    """Return (LocationID-or-coordinates, display name). An address-like query is split into
    city/district/town and resolved most-specific first (town -> district -> city), using the
    parent admin name to disambiguate. Results are cached per query string."""
    raw = _cfg_text(cfg, "location")
    if not raw:
        raise WeatherError("和风天气未配置城市 / LocationID。")
    if _looks_like_id_or_coords(raw):
        return raw, raw
    cached = _geo_cache.get(raw)
    if cached:
        return cached

    city, district, town = _parse_admin_parts(raw)
    attempts: list[tuple[str, dict[str, str]]] = []
    if town and city:  # towns live in the place index, scoped by their city
        attempts.append(("/v2/place/lookup", {"location": town, "adm": city}))
    if town:
        attempts.append(("/v2/place/lookup", {"location": town}))
    if district and city:
        attempts.append(("/v2/city/lookup", {"location": district, "adm": city}))
    if district:
        attempts.append(("/v2/city/lookup", {"location": district}))
    if city:  # covers plain city names too (raw == city)
        attempts.append(("/v2/city/lookup", {"location": city}))
    if raw != city and raw != district and raw != town:
        attempts.append(("/v2/city/lookup", {"location": raw}))

    places: list[dict[str, Any]] = []
    last_error: WeatherError | None = None
    for path, params in attempts:
        query = {"number": "1", "lang": "zh", **params}
        try:
            places = _geo_lookup(cfg, path, query)
        except WeatherError as exc:
            last_error = exc
            continue
        if places:
            break
    if not places:
        if last_error:
            raise last_error
        raise WeatherError(f"和风天气找不到“{raw}”，请换一个写法或直接填 LocationID / 经纬度。")

    place = places[0]
    adm1, adm2, name = str(place.get("adm1", "") or ""), str(place.get("adm2", "") or ""), str(place.get("name") or raw)
    middle = adm2 if adm2 and adm2 != adm1 and not name.startswith(adm2) else ""  # no 北京市北京市海淀区
    result = (str(place.get("id") or raw), f"{adm1}{middle}{name}")
    _geo_cache[raw] = result
    return result


def _precip(day: dict[str, Any]) -> float:
    try:
        return float(day.get("precip") or 0.0)
    except (TypeError, ValueError):
        return 0.0


_DAY_LABELS = ("今天", "明天", "后天")


def _day_line(day: dict[str, Any], index: int) -> str:
    raw_date = str(day.get("fxDate") or "")
    date_part = raw_date[5:] if len(raw_date) == 10 else raw_date  # 2026-12-05 -> 12-05
    label = _DAY_LABELS[index] if index < len(_DAY_LABELS) else "稍后"
    return f"{label}（{date_part}）：{day.get('textDay', '?')}，最低 {day.get('tempMin', '?')}°C / 最高 {day.get('tempMax', '?')}°C"


def _tips(daily: list[dict[str, Any]]) -> list[str]:
    tips: list[str] = []
    today = daily[0] if daily else {}
    tomorrow = daily[1] if len(daily) > 1 else {}

    wet_today = "雨" in str(today.get("textDay", "")) or "雪" in str(today.get("textDay", "")) or _precip(today) > 0.1
    wet_tomorrow = "雨" in str(tomorrow.get("textDay", "")) or "雪" in str(tomorrow.get("textDay", "")) or _precip(tomorrow) > 0.1
    if wet_today and wet_tomorrow:
        tips.append("☔ 今明两天都有降水，出门记得带伞")
    elif wet_today:
        tips.append("☔ 今天有降水，出门记得带伞")
    elif wet_tomorrow:
        tips.append("☂ 明天有降水，晚上记得收衣服、明早带伞")

    try:
        spread = int(today.get("tempMax", 0)) - int(today.get("tempMin", 0))
    except (TypeError, ValueError):
        spread = 0
    if spread >= 10:
        tips.append(f"🧥 昼夜温差 {spread}°C，注意添衣")
    try:
        if int(today.get("tempMin", 99)) <= 0:
            tips.append("🧣 今天最低温在冰点以下，防寒保暖")
    except (TypeError, ValueError):
        pass
    try:
        if int(today.get("uvIndex", 0)) >= 8:
            tips.append("😎 紫外线很强，注意防晒")
    except (TypeError, ValueError):
        pass
    return tips


def _location_list(cfg: dict[str, Any]) -> list[str]:
    """Configured locations; the legacy single `location` string still works."""
    raw = cfg.get("locations")
    items = [str(item).strip() for item in raw if str(item).strip()] if isinstance(raw, list) else []
    if not items:
        legacy = _cfg_text(cfg, "location")
        items = [legacy] if legacy else []
    if not items:
        raise WeatherError("和风天气未配置城市 / LocationID。")
    return items


def _city_section(cfg: dict[str, Any], location: str) -> list[str]:
    """One city's slice of the digest: header line, current conditions, forecast, tips."""
    one = {**cfg, "location": location}
    location_id, display = resolve_location(one)
    now = _request(one, "/v7/weather/now", {"location": location_id}).get("now") or {}
    daily = (_request(one, "/v7/weather/3d", {"location": location_id}).get("daily") or [])[:3]

    lines = [f"▍{display}"]
    now_parts: list[str] = []
    if now.get("temp") is not None:
        feel = f"（体感 {now['feelsLike']}°C）" if now.get("feelsLike") else ""
        now_parts.append(f"当前 {now['temp']}°C{feel}")
    if now.get("text"):
        now_parts.append(str(now["text"]))
    if now.get("humidity"):
        now_parts.append(f"湿度 {now['humidity']}%")
    if now.get("windDir"):
        now_parts.append(f"{now['windDir']}{now.get('windScale', '')}级")
    if now_parts:
        lines.append(" · ".join(now_parts))
    lines.extend(_day_line(day, index) for index, day in enumerate(daily))
    lines.extend(_tips(daily))
    return lines


def get_weather_block(cfg: dict[str, Any]) -> str:
    """The plain-text weather digest for every configured city (whole digest cached 10 minutes)."""
    if not cfg or not cfg.get("enabled"):
        raise WeatherError("天气功能未启用。")
    locations = _location_list(cfg)
    cache_key = (_cfg_text(cfg, "api_host"), _cfg_text(cfg, "api_key"), "|".join(locations))
    cached = _block_cache.get(cache_key)
    if cached and cached[0] > time.monotonic():
        return cached[1]

    sections: list[list[str]] = []
    failures: list[str] = []
    for location in locations:
        try:
            sections.append(_city_section(cfg, location))
        except WeatherError as exc:
            failures.append(f"▍{location}：获取失败（{exc}）")

    if not sections:
        raise WeatherError(failures[0].split("（", 1)[-1].rstrip("）") or "所有城市都获取失败")

    lines: list[str]
    if len(locations) == 1:  # single city: keep the compact one-line header
        sections[0][0] = sections[0][0].removeprefix("▍")
        lines = [f"🌤 今日天气 · {sections[0][0]}"] + sections[0][1:]
    else:
        lines = ["🌤 今日天气"]
        for section in sections:
            lines.extend(section)
    lines.extend(failures)

    block = "\n".join(lines)
    _block_cache[cache_key] = (time.monotonic() + WEATHER_CACHE_SECONDS, block)
    return block
