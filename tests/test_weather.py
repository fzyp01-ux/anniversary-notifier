"""Unit tests for the QWeather (和风天气) integration."""

from __future__ import annotations

from datetime import date
from unittest.mock import MagicMock, patch

import pytest

from app import weather as weather_mod
from app.weather import WeatherError, get_weather_block, resolve_location
from app.storage import SentHistoryStore

CFG = {"enabled": True, "api_host": "abc123.re.qweatherapi.com", "api_key": "K123", "locations": ["深圳"]}


def _resp(payload: dict) -> MagicMock:
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = payload
    return resp


def _geo_payload() -> dict:
    return {"code": "200", "location": [{"id": "101280601", "name": "深圳市", "adm1": "广东省", "adm2": "深圳市"}]}


def _weather_payloads() -> list[dict]:
    now = {"code": "200", "now": {"temp": "5", "feelsLike": "3", "text": "晴", "humidity": "40",
                                  "windDir": "东北风", "windScale": "3"}}
    daily = {"code": "200", "daily": [
        {"fxDate": "2026-12-04", "textDay": "晴", "tempMin": "-2", "tempMax": "8", "precip": "0.0", "uvIndex": "3"},
        {"fxDate": "2026-12-05", "textDay": "小雨", "tempMin": "0", "tempMax": "6", "precip": "2.5", "uvIndex": "1"},
        {"fxDate": "2026-12-06", "textDay": "多云", "tempMin": "1", "tempMax": "9", "precip": "0.0", "uvIndex": "2"},
    ]}
    return [now, daily]


@pytest.fixture(autouse=True)
def _clear_caches():
    weather_mod._geo_cache.clear()
    weather_mod._block_cache.clear()
    yield
    weather_mod._geo_cache.clear()
    weather_mod._block_cache.clear()


@patch("app.weather.requests.get")
def test_resolve_location_looks_up_city_names_once(mock_get):
    mock_get.return_value = _resp(_geo_payload())
    assert resolve_location({**CFG, "location": "深圳"}) == ("101280601", "广东省深圳市")
    assert mock_get.call_count == 1
    assert resolve_location({**CFG, "location": "深圳"}) == ("101280601", "广东省深圳市")  # cached, no second lookup
    assert mock_get.call_count == 1

    assert resolve_location({**CFG, "location": "116.41,39.92"}) == ("116.41,39.92", "116.41,39.92")
    assert resolve_location({**CFG, "location": "101280601"}) == ("101280601", "101280601")


@patch("app.weather.requests.get")
def test_multi_city_block_sections_and_partial_failures(mock_get):
    def geo(name: str, city_id: str) -> dict:
        return {"code": "200", "location": [{"id": city_id, "name": name, "adm1": "广东省", "adm2": "深圳市"}]}

    payloads = [geo("深圳", "101280601")] + _weather_payloads() + [geo("广州", "101280101")]
    # 广州's now call answers with an error -> that city degrades to a failure line, 深圳 still delivered
    payloads.append({"code": "402", "message": "qpm limit"})

    mock_get.side_effect = [_resp(p) for p in payloads]
    cfg = {**CFG, "locations": ["深圳", "广州"]}
    block = get_weather_block(cfg)
    assert block.startswith("🌤 今日天气")
    assert "▍广东省深圳" in block and "当前 5°C" in block and "今天（12-04）：晴，最低 -2°C / 最高 8°C" in block
    assert "▍广州：获取失败" in block and "402" in block


@patch("app.weather.requests.get")
def test_get_weather_block_formats_current_forecast_and_tips(mock_get):
    mock_get.side_effect = [_resp(p) for p in ([_geo_payload()] + _weather_payloads())]
    block = get_weather_block(CFG)
    assert "🌤 今日天气 · 广东省深圳" in block
    assert "当前 5°C（体感 3°C） · 晴 · 湿度 40% · 东北风3级" in block
    assert "今天（12-04）：晴，最低 -2°C / 最高 8°C" in block and "明天（12-05）：小雨，最低 0°C / 最高 6°C" in block
    assert "☂ 明天有降水" in block          # tomorrow is wet, today is not
    assert "🧥 昼夜温差 10°C" in block       # -2 ~ 8
    assert "🧣 今天最低温在冰点以下" in block  # tempMin = -2
    # The digest is cached: a second call within the window makes no further requests.
    assert get_weather_block(CFG) == block
    assert mock_get.call_count == 3


@patch("app.weather.requests.get")
def test_qweather_errors_surface_their_message(mock_get):
    mock_get.return_value = _resp({"code": "401", "message": "invalid key"})
    with pytest.raises(WeatherError, match="401.*invalid key"):
        get_weather_block(CFG)

    mock_get.return_value = _resp(_geo_payload())
    with pytest.raises(WeatherError, match="未配置"):
        get_weather_block({"enabled": True, "api_host": "", "api_key": "", "location": ""})


@patch("main.get_weather_block")
@patch("main.dispatch_notifications", return_value=["bark"])
def test_reminders_get_the_weather_appended(mock_dispatch, mock_block, tmp_path):
    import main
    mock_block.return_value = "🌤 今日天气 · 广东省深圳"
    cfg = {
        "schedule": {"default_remind_days": [0]},
        "notifiers": {"bark": {"enabled": True}},
        "weather": {"enabled": True, "append_to_reminders": True},
        "events": [{"id": "a", "name": "纪念日", "type": "anniversary", "calendar": "solar", "date": "2026-12-04"}],
    }
    assert main.run_check(cfg, date(2026, 12, 4), SentHistoryStore(tmp_path / "h.json")) == 1
    body = mock_dispatch.call_args.kwargs["plain_body"]
    assert "纪念日" in body and body.rstrip().endswith("🌤 今日天气 · 广东省深圳")


@patch("main.get_weather_block")
@patch("main.dispatch_notifications", return_value=["bark"])
def test_daily_weather_report_sends_once_per_day(mock_dispatch, mock_block, tmp_path):
    import main
    mock_block.return_value = "🌤 今日天气 · 广东省深圳"
    cfg = {"notifiers": {"bark": {"enabled": True}}, "weather": {"enabled": True, "send_daily": True}}
    store = SentHistoryStore(tmp_path / "h.json")

    assert main.run_daily_weather(cfg, date(2026, 12, 4), store) is True
    assert mock_dispatch.call_count == 1
    assert mock_dispatch.call_args.kwargs["title"] == "🌤 今日天气"

    assert main.run_daily_weather(cfg, date(2026, 12, 4), store) is False  # deduped
    assert mock_dispatch.call_count == 1

    assert main.run_daily_weather({"weather": {"enabled": False}}, date(2026, 12, 5), store) is False  # disabled
    assert main.run_daily_weather(cfg, date(2026, 12, 5), store) is True   # next day sends again


@patch("app.weather.requests.get")
def test_town_queries_resolve_via_the_place_index_scoped_by_city(mock_get):
    town = _resp({"code": "200", "location": [{"id": "101280308", "name": "示例镇", "adm1": "甲省", "adm2": "乙市"}]})
    mock_get.return_value = town
    assert resolve_location({**CFG, "location": "乙市丙区示例镇"}) == ("101280308", "甲省乙市示例镇")
    call = mock_get.call_args
    assert call.args[0].startswith("https://geoapi.qweather.com/v2/place/lookup")
    assert call.kwargs["params"]["location"] == "示例镇" and call.kwargs["params"]["adm"] == "乙市"


@patch("app.weather.requests.get")
def test_district_queries_resolve_via_the_city_index(mock_get):
    district = _resp({"code": "200", "location": [{"id": "101280604", "name": "丁区", "adm1": "戊省", "adm2": "己市"}]})
    mock_get.return_value = district
    assert resolve_location({**CFG, "location": "己市丁区"}) == ("101280604", "戊省己市丁区")
    call = mock_get.call_args
    assert call.args[0].endswith("/v2/city/lookup")
    assert call.kwargs["params"]["location"] == "丁区" and call.kwargs["params"]["adm"] == "己市"


@patch("app.weather.requests.get")
def test_unresolvable_queries_try_every_level_before_failing(mock_get):
    mock_get.return_value = _resp({"code": "200", "location": []})
    with pytest.raises(WeatherError, match="找不到"):
        resolve_location({**CFG, "location": "乙市丙区示例镇"})
    paths = [call.args[0] for call in mock_get.call_args_list]
    assert len(paths) >= 4  # town(+adm), town, district(+adm), district, full-string fallback
