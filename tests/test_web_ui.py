"""Tests for the local web UI: config store, countdown enrichment, HTTP endpoints, and test push."""

from __future__ import annotations

import json
import urllib.error
import urllib.request
from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
import yaml
from lunar_python import Lunar

from app.calendar_calc import event_config_from_dict
from app.notifiers import NotificationError, dispatch_notifications
from app.web_ui import ConfigStore, WebServer
from main import send_test_push

BASE_CONFIG = {
    "schedule": {
        "timezone": "Asia/Shanghai",
        "push_time": "08:30",
        "run_on_startup": True,
        "default_remind_days": [7, 3, 1, 0],
    },
    "web": {"enabled": True, "host": "127.0.0.1", "port": 8765},
    "notifiers": {
        "wxpusher": {
            "enabled": False,
            "app_token": "",
            "uids": [],
            "topic_ids": [],
            "content_type": 1,
            "api_url": "https://relay.example.com/wxpusher",
        },
        "email": {
            "enabled": False,
            "smtp_host": "smtp.qq.com",
            "smtp_port": 465,
            "use_ssl": True,
            "use_tls": False,
            "username": "",
            "password": "",
            "receivers": [],
        },
        "bark": {
            "enabled": False,
            "server_url": "https://api.day.app",
            "device_keys": [],
            "group": "纪念日提醒",
            "sound": "minuet",
            "icon": "https://example.com/a.png",
        },
        "qq_bot": {
            "enabled": False,
            "mode": "forward",
            "ws_url": "ws://127.0.0.1:3001",
            "listen_host": "0.0.0.0",
            "listen_port": 8088,
            "access_token": "",
            "user_ids": ["123456789"],
            "group_ids": [],
        },
    },
    "events": [
        {"id": "wedding", "name": "结婚纪念日", "type": "anniversary", "calendar": "solar", "date": "2022-05-20", "remind_days": [7, 0], "enabled": True},
        {"id": "trip", "name": "旅行", "type": "countdown", "calendar": "solar", "date": "2027-01-01", "remind_days": [7, 0], "enabled": True},
        {"id": "mom", "name": "妈妈生日", "type": "birthday", "calendar": "lunar", "date": "1970-11-08", "is_leap_month": False, "enabled": True},
        {"id": "old_trip", "name": "过期倒计时", "type": "countdown", "calendar": "solar", "date": "2026-01-01", "remind_days": [0], "enabled": False},
        {"id": "broken", "name": "坏数据", "type": "anniversary", "calendar": "solar", "date": "not-a-date", "enabled": True},
    ],
}

VALID_SCHEDULE = {"push_time": "08:30", "timezone": "Asia/Shanghai", "run_on_startup": True, "default_remind_days": "7, 3, 1, 0"}


def _write_config(path: Path, cfg: dict) -> None:
    path.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")


@pytest.fixture()
def config_path(tmp_path: Path) -> Path:
    path = tmp_path / "config.yaml"
    _write_config(path, BASE_CONFIG)
    return path


@pytest.fixture()
def server(config_path: Path):
    web = WebServer("127.0.0.1", 0, config_path)
    web.start()
    yield f"http://127.0.0.1:{web.httpd.server_address[1]}"
    web.stop()


def _call(url: str, method: str = "GET", body: dict | None = None, headers: dict | None = None) -> tuple[int, bytes]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    request = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read()


def test_event_config_from_dict_defaults_and_validation():
    event = event_config_from_dict({"name": " 纪念日 ", "date": "05-20"}, default_remind_days=[3, 0], index=2)
    assert event.event_id == "ev_2_纪念日"
    assert (event.event_type, event.calendar, event.year, event.month, event.day) == ("anniversary", "solar", None, 5, 20)
    assert event.remind_days == [3, 0] and event.milestone_days == [] and event.channels is None

    with pytest.raises(ValueError, match="Unsupported event type"):
        event_config_from_dict({"name": "x", "type": "weekly", "date": "05-20"})
    with pytest.raises(ValueError, match="Unsupported calendar"):
        event_config_from_dict({"name": "x", "calendar": "julian", "date": "05-20"})


def test_list_events_adds_countdown(config_path: Path):
    events = {item["id"]: item for item in ConfigStore(config_path).list_events(today=date(2026, 12, 3))}

    assert events["trip"]["days_until"] == 29
    assert events["trip"]["next_date"] == "2027-01-01"
    # repeating events count down to the next occurrence: 2027-05-20 is 168 days after 2026-12-03
    assert events["wedding"]["days_until"] == 168
    assert events["wedding"]["next_date"] == "2027-05-20"

    lunar_eighth = Lunar.fromYmd(2026, 11, 8).getSolar()
    expected_mom = date(lunar_eighth.getYear(), lunar_eighth.getMonth(), lunar_eighth.getDay())
    assert events["mom"]["next_date"] == expected_mom.isoformat()
    assert events["mom"]["days_until"] == (expected_mom - date(2026, 12, 3)).days

    assert events["old_trip"]["days_until"] < 0  # disabled events are listed too, flagged as passed
    assert "days_until" not in events["broken"]
    assert events["broken"]["error"]  # the reason is surfaced instead of breaking the whole list
    # raw config fields are passed through unchanged
    assert events["wedding"]["remind_days"] == [7, 0] and events["mom"]["is_leap_month"] is False


def test_save_event_blank_remind_days_follows_schedule_default(config_path: Path):
    store = ConfigStore(config_path)
    base = {"event_id": "new", "name": "新事件", "type": "anniversary", "calendar": "solar", "date": "05-01", "milestone_days": "", "enabled": True}

    store.save_event({**base, "remind_days": "  "})
    stored = next(item for item in yaml.safe_load(config_path.read_text(encoding="utf-8"))["events"] if item["id"] == "new")
    assert "remind_days" not in stored

    store.save_event({**base, "original_id": "new", "event_id": "new", "remind_days": "3, 1，0"})
    stored = next(item for item in yaml.safe_load(config_path.read_text(encoding="utf-8"))["events"] if item["id"] == "new")
    assert stored["remind_days"] == [3, 1, 0]

    with pytest.raises(ValueError, match="事件 ID 已存在"):
        store.save_event({**base, "event_id": "wedding"})
    with pytest.raises(ValueError, match="完整 YYYY-MM-DD"):
        store.save_event({**base, "event_id": "cd", "type": "countdown", "date": "05-01"})
    with pytest.raises(ValueError, match="无法识别"):
        store.save_event({**base, "event_id": "bad_date", "date": "soon"})


def test_save_settings_merges_and_preserves_unknown_keys(config_path: Path):
    saved = ConfigStore(config_path).save_settings({
        "schedule": {"push_time": "09:00", "timezone": "Asia/Shanghai", "run_on_startup": False, "default_remind_days": "3, 1"},
        "notifiers": {
            "wxpusher": {
                "enabled": True, "app_token": " AT_real ", "uids": "UID_A\nUID_B\nUID_A", "topic_ids": "12, 34",
                "content_type": 2, "api_url": "",
            },
            "email": {
                "enabled": False, "smtp_host": "smtp.163.com", "smtp_port": "994", "security": "tls",
                "username": "u", "password": "p", "sender": "", "sender_name": "", "receivers": "a@b.c, d@e.f",
            },
            "bark": {"enabled": True, "server_url": "https://bark.example.com", "device_keys": "k1\nk2", "group": "提醒", "sound": ""},
            "qq_bot": {
                "enabled": False, "mode": "reverse", "ws_url": "", "listen_host": "", "listen_port": 8089,
                "access_token": "t", "user_ids": "1\n2", "group_ids": "",
            },
        },
    })

    schedule = saved["schedule"]
    assert schedule["push_time"] == "09:00"
    assert schedule["run_on_startup"] is False
    assert schedule["default_remind_days"] == [3, 1]

    notifiers = saved["notifiers"]
    wxpusher = notifiers["wxpusher"]
    assert wxpusher["enabled"] is True
    assert wxpusher["app_token"] == "AT_real"
    assert wxpusher["uids"] == ["UID_A", "UID_B"]
    assert wxpusher["topic_ids"] == [12, 34]
    assert wxpusher["content_type"] == 2
    assert "api_url" not in wxpusher  # blank optional field is removed again

    email = notifiers["email"]
    assert (email["use_ssl"], email["use_tls"], email["smtp_port"]) == (False, True, 994)
    assert email["receivers"] == ["a@b.c", "d@e.f"]
    assert email["sender_name"] == "纪念日提醒助手"

    bark = notifiers["bark"]
    assert bark["device_keys"] == ["k1", "k2"]
    assert bark["sound"] == ""
    assert bark["icon"] == "https://example.com/a.png"  # keys the form doesn't know about survive

    qq_bot = notifiers["qq_bot"]
    assert qq_bot["mode"] == "reverse"
    assert qq_bot["listen_host"] == "0.0.0.0"
    assert qq_bot["listen_port"] == 8089
    assert qq_bot["user_ids"] == ["1", "2"]
    assert qq_bot["group_ids"] == []

    on_disk = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert on_disk["web"] == BASE_CONFIG["web"]
    assert len(on_disk["events"]) == len(BASE_CONFIG["events"])
    assert ConfigStore(config_path).get_settings()["notifiers"]["bark"]["icon"] == "https://example.com/a.png"


def test_save_settings_partial_payload(config_path: Path):
    stored_cfg = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    stored_cfg["notifiers"]["email"].update({"use_ssl": False, "use_tls": True})
    _write_config(config_path, stored_cfg)

    saved = ConfigStore(config_path).save_settings({
        "schedule": VALID_SCHEDULE,
        "notifiers": {"email": {"smtp_port": 587, "username": "u", "password": "p", "receivers": "a@b.c"}},
    })["notifiers"]

    # `security` omitted: keep the stored SSL/TLS choice instead of silently resetting it
    email = saved["email"]
    assert (email["use_ssl"], email["use_tls"], email["smtp_port"], email["receivers"]) == (False, True, 587, ["a@b.c"])
    assert email["smtp_host"] == ""  # managed fields the payload leaves out are blanked

    # a channel left out of the payload is switched off; keys the form doesn't manage are kept
    assert saved["wxpusher"] == {"enabled": False, "app_token": "", "uids": [], "topic_ids": [], "content_type": 1, "api_url": "https://relay.example.com/wxpusher"}
    assert saved["bark"]["enabled"] is False
    assert saved["bark"]["icon"] == "https://example.com/a.png"
    assert saved["qq_bot"] == {"enabled": False, "mode": "forward", "ws_url": "", "listen_host": "0.0.0.0", "listen_port": 8088, "access_token": "", "user_ids": [], "group_ids": []}


def test_save_settings_qq_official(config_path: Path):
    payload = {
        "schedule": VALID_SCHEDULE,
        "notifiers": {"qq_official": {"enabled": True, "app_id": " 10203040 ", "app_secret": "s3cr3t", "user_openids": "U1\nU2, U1", "auto_reply": False}},
    }
    with patch("app.web_ui.qq_official_hub") as hub:
        saved = ConfigStore(config_path, Path("custom-data")).save_settings(payload)["notifiers"]["qq_official"]
    section = {"enabled": True, "app_id": "10203040", "app_secret": "s3cr3t", "user_openids": ["U1", "U2"], "group_openids": [], "auto_reply": False}
    assert saved == section
    hub.ensure_started.assert_called_once_with(section, Path("custom-data"))  # connect right after saving

    # leaving the channel out of the payload switches it off and blanks the managed fields;
    # the listener is stopped. A field the form doesn't send keeps its stored value.
    with patch("app.web_ui.qq_official_hub") as hub:
        saved = ConfigStore(config_path).save_settings({"schedule": VALID_SCHEDULE, "notifiers": {}})["notifiers"]["qq_official"]
    assert saved == {"enabled": False, "app_id": "", "app_secret": "", "user_openids": [], "group_openids": [], "auto_reply": False}
    hub.ensure_started.assert_called_once_with(saved, config_path.parent / "data")


def test_http_qq_official_info(server: str, config_path: Path):
    data_dir = config_path.parent / "data"
    data_dir.mkdir()
    (data_dir / "qq_official_contacts.json").write_text(json.dumps({"contacts": [
        {"kind": "user", "openid": "U_1", "name": "小明", "last_seen": "2026-12-03 12:00:00"},
    ]}), encoding="utf-8")

    status, body = _call(server + "/api/qq-official")
    assert status == 200
    payload = json.loads(body)
    assert [contact["openid"] for contact in payload["contacts"]] == ["U_1"]
    assert (payload["status"]["running"], payload["status"]["state"]) == (False, "stopped")


def test_add_qq_official_receiver(config_path: Path):
    store = ConfigStore(config_path)
    assert store.add_qq_official_receiver("user", "U_1") is True
    assert store.add_qq_official_receiver("user", "U_1") is False  # already a receiver
    assert store.add_qq_official_receiver("group", "G_1") is True
    on_disk = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    assert on_disk["notifiers"]["qq_official"] == {"user_openids": ["U_1"], "group_openids": ["G_1"]}
    assert on_disk["events"] == BASE_CONFIG["events"] and on_disk["notifiers"]["bark"] == BASE_CONFIG["notifiers"]["bark"]


def test_http_binding_code_endpoint(server: str):
    status, body = _call(server + "/api/qq-binding-code", "POST", {})
    assert (status, json.loads(body)["error"]) == (400, "机器人还没连上，请先启用并保存，等连接状态变为“已连接”再生成绑定码。")

    with patch("app.web_ui.qq_official_hub") as hub:
        hub.new_binding_code.return_value = {"code": "7KQM2X", "expires_at": "18:10"}
        status, body = _call(server + "/api/qq-binding-code", "POST", {"force": True})
        assert (status, json.loads(body)["binding_code"]) == (200, {"code": "7KQM2X", "expires_at": "18:10"})
        hub.new_binding_code.assert_called_once_with(True)
        hub.binding_code.return_value = {"code": "7KQM2X", "expires_at": "18:10"}
        hub.status = {"running": True, "state": "online"}
        hub.recent_bindings.return_value = [{"seq": 1, "kind": "user", "openid": "U_1", "name": "小明", "time": "2026-12-03 18:05:12"}]
        payload = json.loads(_call(server + "/api/qq-official")[1])
        assert (payload["binding_code"]["code"], payload["bindings"][0]["openid"]) == ("7KQM2X", "U_1")


def test_web_server_shares_its_config_store_with_the_bot_listener(config_path: Path, tmp_path: Path):
    with patch("app.web_ui.qq_official_hub") as hub:
        web = WebServer("127.0.0.1", 0, config_path, tmp_path / "data")
        binder = hub.set_binder.call_args.args[0]
        assert binder.__self__ is web.httpd.config_store and binder.__name__ == "add_qq_official_receiver"
        web.start()
        web.stop()
        hub.set_binder.assert_called_with(None)


@pytest.mark.parametrize(
    "payload, message",
    [
        ({"schedule": {"push_time": "8:30"}, "notifiers": {}}, "HH:MM"),
        ({"schedule": {"push_time": "08:30", "timezone": "Asia/Shanghai", "default_remind_days": "0", "builtin_push_time": "25:00"}, "notifiers": {}}, "内置提醒与天气时间"),
        ({"schedule": {"push_time": "08:30", "timezone": "Mars/Olympus"}, "notifiers": {}}, "时区"),
        ({"schedule": {"push_time": "08:30", "timezone": ""}, "notifiers": {}}, "请填写时区"),
        ({"schedule": {"push_time": "08:30", "timezone": "Asia/Shanghai", "default_remind_days": ""}, "notifiers": {}}, "默认提前提醒天数"),
        ({"schedule": VALID_SCHEDULE, "notifiers": {"bark": {"enabled": True, "device_keys": ""}}}, "Bark 已启用"),
        ({"schedule": VALID_SCHEDULE, "notifiers": {"email": {"enabled": True, "smtp_host": "x", "username": "u", "password": "", "receivers": "a@b.c"}}}, "密码/授权码"),
        ({"schedule": VALID_SCHEDULE, "notifiers": {"email": {"smtp_port": 70000}}}, "SMTP 端口"),
        ({"schedule": VALID_SCHEDULE, "notifiers": {"qq_bot": {"enabled": True, "mode": "sideways"}}}, "连接方式"),
        ({"schedule": VALID_SCHEDULE, "notifiers": {"qq_bot": {"enabled": True, "mode": "forward", "ws_url": "ws://x", "user_ids": "", "group_ids": ""}}}, "QQ 号和群号"),
        ({"schedule": VALID_SCHEDULE, "notifiers": {"qq_official": {"enabled": True, "app_id": "10203040"}}}, "AppSecret"),
        ({"schedule": VALID_SCHEDULE, "notifiers": {"qq_official": {"enabled": True, "app_id": "your_app_id", "app_secret": "s3cr3t"}}}, "AppID 还是示例值"),
        ({"schedule": VALID_SCHEDULE, "notifiers": {"wxpusher": {"enabled": False, "topic_ids": "abc"}}}, "主题 ID"),
        # values copied from config.example.yaml must not be saved as "enabled"
        ({"schedule": VALID_SCHEDULE, "notifiers": {"bark": {"enabled": True, "device_keys": "your_bark_device_key"}}}, "还是示例值"),
        ({"schedule": VALID_SCHEDULE, "notifiers": {"wxpusher": {"enabled": True, "app_token": "AT_xxxxxxxxxxxxxxxxxxxxxxxx", "uids": "UID_abc"}}}, "appToken 还是示例值"),
        ({"schedule": VALID_SCHEDULE, "notifiers": {"email": {"enabled": True, "smtp_host": "smtp.qq.com", "username": "your_email@qq.com", "password": "secret", "receivers": "a@b.c"}}}, "用户名还是示例值"),
        ({"schedule": VALID_SCHEDULE, "notifiers": {"wechat_test": {"enabled": True, "app_id": "wx123", "app_secret": "s", "template_id": "t"}}}, "OpenID"),
        ({"schedule": VALID_SCHEDULE, "notifiers": {"wechat_test": {"enabled": True, "app_id": "your_test_app_id", "app_secret": "s", "template_id": "t", "openids": "oABC"}}}, "还是示例值"),
        ({"schedule": VALID_SCHEDULE, "notifiers": {}, "weather": {"enabled": True, "api_key": "k", "location": "深圳"}}, "API Host"),
        ({"schedule": VALID_SCHEDULE, "notifiers": {}, "weather": {"enabled": True, "api_host": "h.re.qweatherapi.com", "api_key": "your_qweather_api_key", "locations": "深圳"}}, "还是示例值"),
    ],
)
def test_save_settings_rejects_invalid_input(config_path: Path, payload: dict, message: str):
    with pytest.raises(ValueError, match=message):
        ConfigStore(config_path).save_settings(payload)
    assert yaml.safe_load(config_path.read_text(encoding="utf-8")) == BASE_CONFIG  # nothing was written


def test_http_pages_and_static_files(server: str):
    status, body = _call(server + "/")
    assert status == 200
    assert b"static/app.js" in body and b"el-table" in body

    status, body = _call(server + "/static/vendor/vue.global.prod.js")
    assert status == 200 and len(body) > 100_000
    status, _ = _call(server + "/static/app.js")
    assert status == 200

    assert _call(server + "/static/nope.js")[0] == 404
    assert _call(server + "/static/../web_ui.py")[0] == 404
    assert _call(server + "/api/nope")[0] == 404


def test_http_events_roundtrip_and_origin_checks(server: str):
    status, body = _call(server + "/api/events")
    events = {item["id"]: item for item in json.loads(body)["events"]}
    assert status == 200
    assert events["trip"]["days_until"] is not None
    assert "days_until" not in events["broken"]

    payload = {
        "original_id": "", "event_id": "http_new", "name": "接口测试", "type": "countdown", "calendar": "solar",
        "date": "2030-01-01", "remind_days": "3, 0", "milestone_days": "", "note": "", "enabled": True,
    }
    status, body = _call(server + "/api/events", "POST", payload)
    assert status == 200
    assert json.loads(body)["event"]["id"] == "http_new"

    # requests a cross-site page or a rebinding hostname could produce are refused before touching the config
    assert _call(server + "/api/events", "POST", payload, headers={"Origin": "http://evil.example"})[0] == 403
    assert _call(server + "/api/events", "POST", payload, headers={"Content-Type": "text/plain"})[0] == 403
    assert _call(server + "/api/events", "DELETE", {}, headers={"Host": "evil.example"})[0] == 403
    assert _call(server + "/api/settings", headers={"Host": "evil.example"})[0] == 403
    assert _call(server + "/api/events", "POST", {"event_id": "bad", "name": "x", "date": "soon"})[0] == 400

    assert _call(server + "/api/events/http_new", "DELETE", {})[0] == 200
    assert _call(server + "/api/events/http_new", "DELETE", {})[0] == 404


def test_http_settings_roundtrip(server: str):
    status, body = _call(server + "/api/settings")
    settings = json.loads(body)["settings"]
    assert status == 200
    assert settings["notifiers"]["bark"]["icon"] == "https://example.com/a.png"
    assert settings["notifiers"]["qq_bot"]["user_ids"] == ["123456789"]
    assert settings["schedule"]["push_time"] == "08:30"

    payload = {
        "schedule": {**VALID_SCHEDULE, "push_time": "07:45"},
        "notifiers": {
            "wxpusher": {"enabled": True, "app_token": "AT_x", "uids": "UID_1\n", "topic_ids": "", "content_type": 1, "api_url": ""},
            "email": {"security": "ssl", "smtp_port": 465, "username": "", "password": "", "sender": "", "sender_name": "", "receivers": ""},
            "bark": {"enabled": False, "server_url": "https://api.day.app", "device_keys": "", "group": "纪念日提醒", "sound": "minuet"},
            "qq_bot": {"mode": "forward", "ws_url": "ws://127.0.0.1:3001", "listen_host": "0.0.0.0", "listen_port": 8088, "access_token": "", "user_ids": "123456789", "group_ids": ""},
        },
    }
    status, body = _call(server + "/api/settings", "POST", payload)
    assert status == 200
    saved = json.loads(body)["settings"]
    assert saved["schedule"]["push_time"] == "07:45"
    assert saved["notifiers"]["wxpusher"]["uids"] == ["UID_1"]

    assert _call(server + "/api/settings", "POST", {"schedule": {"push_time": "nope"}, "notifiers": {}})[0] == 400


def test_http_test_push_reports_each_channel(server: str, config_path: Path):
    cfg = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    cfg["notifiers"]["bark"].update({"enabled": True, "device_keys": ["k1"]})
    cfg["notifiers"]["email"].update({"enabled": True, "username": "u@qq.com", "password": "p", "receivers": ["r@qq.com"]})
    _write_config(config_path, cfg)

    def fake_dispatch(notifiers_cfg, title, summary, plain_body, html_body, failures=None, **kwargs):
        failures.extend([("email", "login failed")])
        return ["bark"]

    with patch("app.web_ui.dispatch_notifications", side_effect=fake_dispatch) as mock_dispatch:
        status, body = _call(server + "/api/test-push", "POST", {})
    assert status == 200
    assert json.loads(body)["result"] == {"succeeded": ["bark"], "failed": [{"channel": "email", "error": "login failed"}]}
    assert mock_dispatch.call_args.kwargs["notifiers_cfg"]["bark"]["device_keys"] == ["k1"]

    cfg["notifiers"]["bark"]["enabled"] = False
    cfg["notifiers"]["email"]["enabled"] = False
    _write_config(config_path, cfg)
    status, body = _call(server + "/api/test-push", "POST", {})
    assert status == 400
    assert "没有已启用" in json.loads(body)["error"]


def test_dispatch_notifications_collects_failures():
    notifiers_cfg = {
        "wxpusher": {"enabled": True, "app_token": "AT_x", "uids": ["UID_1"]},
        "bark": {"enabled": True, "device_keys": ["k1"]},
    }

    def respond(url, json=None, timeout=None):
        response = MagicMock()
        response.json.return_value = {"code": 1000} if "wxpusher" in url else {"code": 200}
        return response

    with patch("app.notifiers.requests.post", side_effect=respond):
        assert dispatch_notifications(notifiers_cfg, "t", "s", "b", "<p>b</p>") == ["wxpusher", "bark"]
        failures = []
        assert dispatch_notifications(notifiers_cfg, "t", "s", "b", "<p>b</p>", failures=failures) == ["wxpusher", "bark"]
    assert failures == []

    with patch("app.notifiers.requests.post", side_effect=ConnectionError("network down")):
        failures = []
        with pytest.raises(NotificationError):
            dispatch_notifications(notifiers_cfg, "t", "s", "b", "<p>b</p>", failures=failures)
    assert [channel for channel, _ in failures] == ["wxpusher", "bark"]
    assert all("network down" in message for _, message in failures)


def test_send_test_push_exit_status():
    cfg = {"notifiers": {"bark": {"enabled": True, "device_keys": ["k1"]}}}
    tz = ZoneInfo("Asia/Shanghai")
    with patch("main.dispatch_notifications", return_value=["bark"]):
        assert send_test_push(cfg, tz) is True
    with patch("main.dispatch_notifications", side_effect=NotificationError("bark: boom")):
        assert send_test_push(cfg, tz) is False
    with patch("main.dispatch_notifications", return_value=[]):
        assert send_test_push({"notifiers": {}}, tz) is False


def test_build_query_reply_lists_events_of_one_type(config_path: Path) -> None:
    store = ConfigStore(config_path)
    reply = store.build_query_reply("birthday")
    assert reply is not None and reply.splitlines()[0] == "🎂 生日清单（共 1 个）"
    assert "🎂 妈妈生日（农历 11-08）：" in reply
    assert "结婚纪念日" not in reply and "旅行" not in reply  # other types stay out

    reply = store.build_query_reply("anniversary")
    assert "💖 结婚纪念日" in reply and "⚠️ 坏数据" in reply  # broken entries are reported, not silently dropped

    reply = store.build_query_reply("countdown")
    assert "⏳ 旅行（公历 2027-01-01）：" in reply and "过期倒计时" not in reply  # disabled events stay hidden

    assert store.build_query_reply("nope") is None


def test_with_countdown_adds_progress_facts():
    from app.web_ui import _with_countdown

    row = _with_countdown({"id": "w", "name": "婚", "type": "anniversary", "calendar": "solar", "date": "2022-05-20"}, date(2026, 12, 4))
    assert (row["next_date"], row["days_until"], row["years_next"]) == ("2027-05-20", 167, 5)
    assert row["elapsed_days"] == (date(2026, 12, 4) - date(2022, 5, 20)).days
    assert row["age_now"] is None

    row = _with_countdown({"id": "b", "name": "明", "type": "birthday", "calendar": "solar", "date": "1996-10-15"}, date(2026, 12, 4))
    assert (row["age_now"], row["years_next"]) == (30, 31)

    row = _with_countdown({"id": "bad", "type": "anniversary", "calendar": "solar", "date": "not-a-date"}, date(2026, 12, 4))
    assert "error" in row


def test_build_query_reply_answers_weather(config_path: Path) -> None:
    store = ConfigStore(config_path)
    reply = store.build_query_reply("weather")
    assert reply is not None and "天气暂时拿不到" in reply  # BASE_CONFIG has no weather configured

    with patch("app.web_ui.get_weather_block", return_value="🌤 今日天气 · 深圳"):
        assert store.build_query_reply("weather") == "🌤 今日天气 · 深圳"


def test_weather_locations_migration_and_builtin_normalization(config_path: Path) -> None:
    store = ConfigStore(config_path)
    # legacy single `location` migrates into the `locations` list and the old key disappears
    stored = store.save_settings({"schedule": VALID_SCHEDULE, "notifiers": {}, "weather": {
        "enabled": False, "api_host": "h.re.qweatherapi.com", "api_key": "K", "location": "深圳"}})
    assert stored["weather"]["locations"] == ["深圳"] and "location" not in stored["weather"]

    # builtin categories round-trip with their own remind days; blank days fall back to defaults
    stored = store.save_settings({"schedule": VALID_SCHEDULE, "notifiers": {}, "weather": {"enabled": False},
                                  "builtin_events": {"holidays": {"enabled": True, "remind_days": "5, 1, 0"},
                                                     "solar_terms": {"enabled": False, "remind_days": ""}}})
    assert stored["builtin_events"]["holidays"] == {"enabled": True, "remind_days": [5, 1, 0]}
    assert stored["builtin_events"]["solar_terms"] == {"enabled": False, "remind_days": [0]}
    assert stored["builtin_events"]["modern"]["remind_days"] == [3, 0]  # untouched category keeps defaults


def test_gateway_base_path_routing_and_host_bypass(config_path: Path, tmp_path: Path) -> None:
    from app.web_ui import WebServer

    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: N802
            return None

    server = WebServer("127.0.0.1", 0, config_path, tmp_path / "d", base_path="/app/anniversary-notifier")
    server.start()
    opener = urllib.request.build_opener(_NoRedirect)
    base = f"http://127.0.0.1:{server.httpd.server_address[1]}/app/anniversary-notifier"
    try:
        # the bare prefix redirects to a trailing slash so relative asset URLs resolve
        with pytest.raises(urllib.error.HTTPError) as exc:
            opener.open(base, timeout=5)
        assert (exc.value.code, exc.value.headers["Location"]) == (308, "/app/anniversary-notifier/")

        # under the gateway the Host is the NAS domain, not an IP — base-path mode must allow it
        req = urllib.request.Request(base + "/api/settings", headers={"Host": "nas.example.com"})
        with urllib.request.urlopen(req, timeout=5) as resp:
            assert json.load(resp)["settings"]["schedule"]["push_time"] == "08:30"

        # the page itself carries relative asset references, and stray paths outside the prefix 404
        with urllib.request.urlopen(base + "/", timeout=5) as resp:
            body = resp.read().decode("utf-8")
        assert 'src="static/app.js"' in body and 'src="/static' not in body
        assert urllib.request.urlopen(urllib.request.Request(base + "/static/app.js"), timeout=5).status == 200
        with pytest.raises(urllib.error.HTTPError, match="404"):
            opener.open(f"http://127.0.0.1:{server.httpd.server_address[1]}/api/settings", timeout=5)
    finally:
        server.stop()
