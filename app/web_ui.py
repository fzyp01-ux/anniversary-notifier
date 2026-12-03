"""Small local web UI for managing anniversary/countdown events and push settings.

The page itself (Vue 3 + Element Plus, no build step) lives in app/web_static/.
"""

from __future__ import annotations

import ipaddress
import json
import logging
import os
import re
import socket
import tempfile
import threading
from datetime import date, datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import socketserver
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import yaml

from app.calendar_calc import event_config_from_dict, parse_event_date, progress_info, summarize_event
from app.notifiers import NotificationError, build_test_message, dispatch_notifications
from app.builtin_events import CATEGORY_LABELS, DEFAULT_REMIND_DAYS
from app.qq_official import CONTACTS_FILE, ContactStore, qq_official_hub, split_lines
from app.weather import WeatherError, get_weather_block

logger = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).resolve().parent / "web_static"
_STATIC_TYPES = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
}
_TIME_RE = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
WRITE_PATHS = ("/api/events", "/api/settings", "/api/test-push", "/api/qq-binding-code", "/api/weather-test")


def _load_config(path: Path) -> dict[str, Any]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Configuration root must be a YAML mapping.")
    return data


def _timezone(cfg: dict[str, Any]) -> ZoneInfo:
    schedule = cfg.get("schedule")
    tz_name = str(schedule.get("timezone", "Asia/Shanghai") if isinstance(schedule, dict) else "Asia/Shanghai")
    try:
        return ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError, KeyError, TypeError):
        return ZoneInfo("Asia/Shanghai")


def _parse_int_list(value: Any, field_name: str) -> list[int]:
    if isinstance(value, list):
        raw_values = value
    else:
        raw_values = str(value or "").replace("，", ",").split(",")
    result: list[int] = []
    for raw in raw_values:
        text = str(raw).strip()
        if not text:
            continue
        try:
            number = int(text)
        except ValueError as exc:
            raise ValueError(f"{field_name} 必须是逗号分隔的整数。") from exc
        if number < 0:
            raise ValueError(f"{field_name} 不能包含负数。")
        result.append(number)
    return sorted(set(result), reverse=True)


def _normalize_event(payload: dict[str, Any], existing: dict[str, Any] | None = None) -> dict[str, Any]:
    event = dict(existing or {})
    event_id = str(payload.get("event_id", "")).strip()
    name = str(payload.get("name", "")).strip()
    event_type = str(payload.get("type", "anniversary")).strip().lower()
    calendar = str(payload.get("calendar", "solar")).strip().lower()
    event_date = str(payload.get("date", "")).strip()
    if not event_id or not name or not event_date:
        raise ValueError("事件 ID、名称和日期不能为空。")
    if any(ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_-" for ch in event_id):
        raise ValueError("事件 ID 只能包含字母、数字、下划线和短横线。")
    if event_type not in {"anniversary", "birthday", "countdown"}:
        raise ValueError("事件类型无效。")
    if calendar not in {"solar", "lunar"}:
        raise ValueError("历法必须是 solar 或 lunar。")
    try:
        year, month, day = parse_event_date(event_date)
    except ValueError:
        raise ValueError(f"日期“{event_date}”无法识别，请按 YYYY-MM-DD 或 MM-DD 填写。") from None
    if event_type == "countdown" and year is None:
        raise ValueError("一次性倒计时必须使用完整 YYYY-MM-DD 日期。")
    if not 1 <= month <= 12 or not 1 <= day <= 31:
        raise ValueError("日期中的月份或日期无效。")

    event.update({
        "id": event_id,
        "name": name,
        "type": event_type,
        "calendar": calendar,
        "date": event_date,
        "milestone_days": _parse_int_list(payload.get("milestone_days", ""), "里程碑天数"),
        "note": str(payload.get("note", "")).strip(),
        "enabled": bool(payload.get("enabled", True)),
    })
    raw_remind = payload.get("remind_days", "")
    if isinstance(raw_remind, str) and not raw_remind.strip():
        event.pop("remind_days", None)  # blank field: follow schedule.default_remind_days
    else:
        event["remind_days"] = _parse_int_list(raw_remind, "提前提醒天数")
    if calendar == "lunar":
        event["is_leap_month"] = bool(payload.get("is_leap_month", event.get("is_leap_month", False)))
    elif "is_leap_month" in event:
        event.pop("is_leap_month")
    return event


def _with_countdown(item: dict[str, Any], today: date) -> dict[str, Any]:
    """Add progress facts (next date, days until, elapsed days, current age) to a raw event entry;
    broken entries get an `error` instead."""
    result = dict(item)
    try:
        info = progress_info(event_config_from_dict(item), today)
    except (KeyError, TypeError, ValueError) as exc:
        result["error"] = str(exc)
        return result
    result.update(info)
    return result


def _text(data: dict[str, Any], key: str, default: str = "") -> str:
    return str(data.get(key, default) or "").strip()


def _port(value: Any, field_name: str) -> int:
    try:
        port = int(str(value).strip())
    except ValueError:
        raise ValueError(f"{field_name}必须是 1-65535 之间的整数。") from None
    if not 1 <= port <= 65535:
        raise ValueError(f"{field_name}必须是 1-65535 之间的整数。")
    return port


def _lines(value: Any, field_name: str, convert: Any = str) -> list[Any]:
    """Parse a textarea (or list) into unique non-empty items; one per line, commas also accepted."""
    raw_values = value if isinstance(value, list) else re.split(r"[\r\n,，]+", str(value or ""))
    items: list[Any] = []
    for raw in raw_values:
        text = str(raw).strip()
        if not text:
            continue
        try:
            converted = convert(text)
        except ValueError:
            raise ValueError(f"{field_name}里有无法识别的值“{text}”。") from None
        if converted not in items:
            items.append(converted)
    return items


def _looks_like_placeholder(value: str) -> bool:
    lowered = value.strip().lower()
    return lowered.startswith("your_") or "xxxx" in lowered


def _reject_placeholders(section: dict[str, Any], fields: dict[str, str], channel: str) -> None:
    """Catch values that were never replaced after copying config.example.yaml."""
    for key, label in fields.items():
        values = section[key] if isinstance(section[key], list) else [section[key]]
        if any(_looks_like_placeholder(str(value)) for value in values):
            raise ValueError(f"{channel} 已启用，但{label}还是示例值，请换成你自己的。")


def _normalize_wxpusher(data: dict[str, Any], existing: dict[str, Any]) -> dict[str, Any]:
    section = dict(existing)
    try:
        content_type = int(data.get("content_type", 1) or 1)
    except ValueError:
        content_type = 0
    if content_type not in (1, 2, 3):
        raise ValueError("WxPusher 的内容格式无效。")
    section.update({
        "enabled": bool(data.get("enabled", False)),
        "app_token": _text(data, "app_token"),
        "uids": _lines(data.get("uids"), "WxPusher UID"),
        "topic_ids": _lines(data.get("topic_ids"), "WxPusher 主题 ID", int),
        "content_type": content_type,
    })
    if "api_url" in data:  # optional relay endpoint; blank means "use the official API"
        if api_url := _text(data, "api_url"):
            section["api_url"] = api_url
        else:
            section.pop("api_url", None)
    if section["enabled"]:
        if not section["app_token"]:
            raise ValueError("WxPusher 已启用，但 appToken 为空。")
        if not section["uids"] and not section["topic_ids"]:
            raise ValueError("WxPusher 已启用，但 UID 和主题 ID 至少要填一个。")
        _reject_placeholders(section, {"app_token": " appToken ", "uids": " UID "}, "WxPusher")
    return section


def _normalize_email(data: dict[str, Any], existing: dict[str, Any]) -> dict[str, Any]:
    section = dict(existing)
    security = str(data.get("security", "")).strip().lower()
    if not security:  # clients that don't send `security`: derive it from the stored flags
        security = "ssl" if existing.get("use_ssl", True) else ("tls" if existing.get("use_tls") else "none")
    if security not in ("ssl", "tls", "none"):
        raise ValueError("邮件加密方式无效。")
    section.update({
        "enabled": bool(data.get("enabled", False)),
        "smtp_host": _text(data, "smtp_host"),
        "smtp_port": _port(data.get("smtp_port", 465), "SMTP 端口"),
        "use_ssl": security == "ssl",
        "use_tls": security == "tls",
        "username": _text(data, "username"),
        "password": _text(data, "password"),
        "sender": _text(data, "sender"),
        "sender_name": _text(data, "sender_name") or "纪念日提醒助手",
        "receivers": _lines(data.get("receivers"), "收件人"),
    })
    if section["enabled"]:
        missing = [label for key, label in (("smtp_host", "SMTP 服务器"), ("username", "用户名"), ("password", "密码/授权码")) if not section[key]]
        if missing:
            raise ValueError(f"邮件已启用，但{'、'.join(missing)}为空。")
        if not section["receivers"]:
            raise ValueError("邮件已启用，但收件人为空。")
        _reject_placeholders(section, {"username": "用户名", "password": "密码/授权码", "receivers": "收件人"}, "邮件")
    return section


def _normalize_bark(data: dict[str, Any], existing: dict[str, Any]) -> dict[str, Any]:
    section = dict(existing)
    section.update({
        "enabled": bool(data.get("enabled", False)),
        "server_url": _text(data, "server_url") or "https://api.day.app",
        "device_keys": _lines(data.get("device_keys"), "Bark 设备 Key"),
        "group": _text(data, "group"),
        "sound": _text(data, "sound"),
    })
    if section["enabled"] and not section["device_keys"]:
        raise ValueError("Bark 已启用，但设备 Key 为空。")
    if section["enabled"]:
        _reject_placeholders(section, {"device_keys": "设备 Key "}, "Bark")
    return section


def _normalize_qq_bot(data: dict[str, Any], existing: dict[str, Any]) -> dict[str, Any]:
    section = dict(existing)
    mode = str(data.get("mode", "forward")).strip().lower() or "forward"
    if mode not in ("forward", "reverse"):
        raise ValueError("QQ 机器人的连接方式无效。")
    section.update({
        "enabled": bool(data.get("enabled", False)),
        "mode": mode,
        "ws_url": _text(data, "ws_url"),
        "listen_host": _text(data, "listen_host") or "0.0.0.0",
        "listen_port": _port(data.get("listen_port", 8088), "反向 WebSocket 端口"),
        "access_token": _text(data, "access_token"),
        "user_ids": _lines(data.get("user_ids"), "QQ 号"),
        "group_ids": _lines(data.get("group_ids"), "QQ 群号"),
    })
    if section["enabled"]:
        if not section["user_ids"] and not section["group_ids"]:
            raise ValueError("QQ 机器人已启用，但 QQ 号和群号至少要填一个。")
        if mode == "forward" and not section["ws_url"]:
            raise ValueError("QQ 机器人已启用，正向连接需要填写 WS 地址。")
    return section


def _normalize_qq_official(data: dict[str, Any], existing: dict[str, Any]) -> dict[str, Any]:
    """QQ official bot (QQ 开放平台). Receiver openids may stay empty on a first save: they are only
    discovered once the gateway is connected, so blocking the save would make the setup impossible."""
    section = dict(existing)
    section.update({
        "enabled": bool(data.get("enabled", False)),
        "app_id": _text(data, "app_id"),
        "app_secret": _text(data, "app_secret"),
        "user_openids": split_lines(data.get("user_openids")),
        "group_openids": split_lines(data.get("group_openids")),
        "auto_reply": bool(data.get("auto_reply", existing.get("auto_reply", True))),
    })
    if section["enabled"]:
        missing = [label for key, label in (("app_id", "AppID"), ("app_secret", "AppSecret")) if not section[key]]
        if missing:
            raise ValueError(f"QQ 官方机器人已启用，但{'、'.join(missing)}为空。")
        _reject_placeholders(section, {"app_id": " AppID ", "app_secret": " AppSecret "}, "QQ 官方机器人")
    return section


def _normalize_wechat_test(data: dict[str, Any], existing: dict[str, Any]) -> dict[str, Any]:
    """WeChat test account (微信公众平台测试号) template push."""
    section = dict(existing)
    section.update({
        "enabled": bool(data.get("enabled", False)),
        "app_id": _text(data, "app_id"),
        "app_secret": _text(data, "app_secret"),
        "template_id": _text(data, "template_id"),
        "openids": _lines(data.get("openids"), "OpenID"),
    })
    if section["enabled"]:
        missing = [label for key, label in (
            ("app_id", "appID"), ("app_secret", "appSecret"),
            ("template_id", "模板 ID"), ("openids", "OpenID")) if not section[key]]
        if missing:
            raise ValueError(f"微信测试号已启用，但{'、'.join(missing)}为空。")
        _reject_placeholders(section, {"app_id": " appID ", "app_secret": " appSecret ",
                                       "template_id": " 模板 ID ", "openids": " OpenID "}, "微信测试号")
    return section


def _normalize_weather(data: dict[str, Any], existing: dict[str, Any]) -> dict[str, Any]:
    """QWeather (和风天气) source for the daily digest and the QQ "天气" query."""
    section = dict(existing)
    locations = _lines(data.get("locations"), "城市")
    if not locations:
        legacy = _text(data, "location") or _text(existing, "location")
        if legacy:
            locations = [legacy]  # accept / migrate the legacy single-city field
    section.update({
        "enabled": bool(data.get("enabled", False)),
        "api_host": _text(data, "api_host") or _text(existing, "api_host"),
        "api_key": _text(data, "api_key") or _text(existing, "api_key"),
        "locations": locations,
        "send_daily": bool(data.get("send_daily", True)),
        "append_to_reminders": bool(data.get("append_to_reminders", True)),
    })
    section.pop("location", None)
    if section["enabled"]:
        missing = [label for key, label in (
            ("api_host", "API Host"), ("api_key", "API Key")) if not section[key]]
        if not section["locations"]:
            missing.append("城市")
        if missing:
            raise ValueError(f"天气已启用，但{'、'.join(missing)}为空。")
        _reject_placeholders(section, {"api_host": " API Host ", "api_key": " API Key "}, "天气")
    return section


def _normalize_builtin_events(data: dict[str, Any], existing: dict[str, Any]) -> dict[str, Any]:
    """Holidays / solar terms / notable days: one switch (and remind days) per category."""
    incoming = data or {}  # `data` is already the builtin_events mapping
    section: dict[str, Any] = {}
    for category, default_days in DEFAULT_REMIND_DAYS.items():
        cat_in = incoming.get(category) or {}
        raw_days = cat_in.get("remind_days")
        if isinstance(raw_days, str) and not raw_days.strip():
            raw_days = ",".join(str(d) for d in default_days)
        days = _parse_int_list(raw_days if raw_days is not None else default_days, f"{CATEGORY_LABELS[category]}提醒天数")
        if not days:
            days = list(default_days)
        section[category] = {"enabled": bool(cat_in.get("enabled", False)), "remind_days": days}
    return section


def _notifier_sections(cfg: dict[str, Any]) -> dict[str, dict[str, Any]]:
    notifiers = cfg.get("notifiers")
    if not isinstance(notifiers, dict):
        return {}
    return {name: dict(section) if isinstance(section, dict) else {} for name, section in notifiers.items()}


def _normalize_settings(payload: dict[str, Any], cfg: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    """Validate the settings form and merge it into the stored schedule/notifiers sections."""
    schedule_in = payload.get("schedule") or {}
    push_time = str(schedule_in.get("push_time", "")).strip()
    if not _TIME_RE.match(push_time):
        raise ValueError("我的提醒时间的格式应为 HH:MM，例如 08:30。")
    builtin_push_time = str(schedule_in.get("builtin_push_time", "")).strip() or "08:00"
    if not _TIME_RE.match(builtin_push_time):
        raise ValueError("内置提醒与天气时间的格式应为 HH:MM，例如 08:00。")
    tz_name = str(schedule_in.get("timezone", "")).strip()
    if not tz_name:
        raise ValueError("请填写时区，例如 Asia/Shanghai。")
    try:
        ZoneInfo(tz_name)
    except (ZoneInfoNotFoundError, ValueError, KeyError, TypeError):
        raise ValueError(f"无法识别时区“{tz_name}”，请填写类似 Asia/Shanghai 的时区名。") from None
    default_days = _parse_int_list(schedule_in.get("default_remind_days", ""), "默认提前提醒天数")
    if not default_days:
        raise ValueError("默认提前提醒天数至少要填一个，例如 0。")
    schedule = dict(cfg["schedule"]) if isinstance(cfg.get("schedule"), dict) else {}
    schedule.update({
        "timezone": tz_name,
        "push_time": push_time,
        "builtin_push_time": builtin_push_time,
        "run_on_startup": bool(schedule_in.get("run_on_startup", True)),
        "default_remind_days": default_days,
        "birthday_midnight_burst": bool(schedule_in.get("birthday_midnight_burst", True)),
    })

    notifiers_in = payload.get("notifiers") or {}
    current = _notifier_sections(cfg)
    notifiers = dict(current)
    notifiers["wxpusher"] = _normalize_wxpusher(notifiers_in.get("wxpusher") or {}, current.get("wxpusher") or {})
    notifiers["email"] = _normalize_email(notifiers_in.get("email") or {}, current.get("email") or {})
    notifiers["bark"] = _normalize_bark(notifiers_in.get("bark") or {}, current.get("bark") or {})
    notifiers["qq_bot"] = _normalize_qq_bot(notifiers_in.get("qq_bot") or {}, current.get("qq_bot") or {})
    notifiers["qq_official"] = _normalize_qq_official(notifiers_in.get("qq_official") or {}, current.get("qq_official") or {})
    notifiers["wechat_test"] = _normalize_wechat_test(notifiers_in.get("wechat_test") or {}, current.get("wechat_test") or {})
    weather = _normalize_weather(payload.get("weather") or {}, cfg.get("weather") if isinstance(cfg.get("weather"), dict) else {})
    builtin = _normalize_builtin_events(payload.get("builtin_events") or {}, cfg.get("builtin_events") if isinstance(cfg.get("builtin_events"), dict) else {})
    return schedule, notifiers, weather, builtin


class ConfigStore:
    """Reads and atomically rewrites the YAML config that the daemon also reads."""

    def __init__(self, config_path: Path, data_dir: Path | None = None) -> None:
        self.config_path = config_path
        self.data_dir = data_dir or config_path.parent / "data"
        self.lock = threading.RLock()

    def list_events(self, today: date | None = None) -> list[dict[str, Any]]:
        with self.lock:
            cfg = _load_config(self.config_path)
            if today is None:
                today = datetime.now(_timezone(cfg)).date()
            return [_with_countdown(item, today) for item in cfg.get("events", []) if isinstance(item, dict)]

    def save_event(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            cfg = _load_config(self.config_path)
            raw_events = cfg.setdefault("events", [])
            if not isinstance(raw_events, list):
                raise ValueError("配置中的 events 必须是列表。")
            original_id = str(payload.get("original_id", "")).strip()
            existing_index = next((i for i, item in enumerate(raw_events) if isinstance(item, dict) and str(item.get("id", "")) == original_id), None)
            duplicate = next((item for item in raw_events if isinstance(item, dict) and str(item.get("id", "")) == str(payload.get("event_id", "")).strip() and str(item.get("id", "")) != original_id), None)
            if duplicate is not None:
                raise ValueError("事件 ID 已存在，请换一个。")
            existing = raw_events[existing_index] if existing_index is not None else None
            event = _normalize_event(payload, existing)
            if existing_index is None:
                raw_events.append(event)
            else:
                raw_events[existing_index] = event
            self._write_config(cfg)
            return event

    def delete_event(self, event_id: str) -> None:
        with self.lock:
            cfg = _load_config(self.config_path)
            raw_events = cfg.get("events", [])
            if not isinstance(raw_events, list):
                raise ValueError("配置中的 events 必须是列表。")
            kept = [item for item in raw_events if not isinstance(item, dict) or str(item.get("id", "")) != event_id]
            if len(kept) == len(raw_events):
                raise KeyError(event_id)
            cfg["events"] = kept
            self._write_config(cfg)

    def get_settings(self) -> dict[str, Any]:
        with self.lock:
            cfg = _load_config(self.config_path)
            weather = dict(cfg.get("weather") or {})
            builtin = dict(cfg.get("builtin_events") or {})
            return {"schedule": dict(cfg.get("schedule") or {}), "notifiers": _notifier_sections(cfg), "weather": weather, "builtin_events": builtin}

    _QUERY_HEADERS = {"birthday": "🎂 生日清单", "anniversary": "💖 纪念日清单", "countdown": "⏳ 倒计时清单"}

    def build_query_reply(self, event_type: str) -> str | None:
        """Answer a QQ bot menu command with every enabled event of that type."""
        if event_type == "weather":
            with self.lock:
                weather_cfg = dict(_load_config(self.config_path).get("weather") or {})
            try:
                return get_weather_block(weather_cfg)
            except WeatherError as exc:
                return f"天气暂时拿不到：{exc}"
        header = self._QUERY_HEADERS.get(event_type)
        if header is None:
            return None
        with self.lock:
            cfg = _load_config(self.config_path)
            today = datetime.now(_timezone(cfg)).date()
            items = [item for item in cfg.get("events", []) if isinstance(item, dict)]
        lines: list[str] = []
        for item in items:
            if str(item.get("type", "")) != event_type or not item.get("enabled", True):
                continue
            try:
                lines.append(summarize_event(event_config_from_dict(item), today))
            except Exception as exc:
                lines.append(f"⚠️ {item.get('name', item.get('id', '未命名事件'))}：{exc}")
        if not lines:
            return f"{header}\n\n还没有这类事件，到管理页添加一个吧。"
        return f"{header}（共 {len(lines)} 个）\n\n" + "\n".join(lines)

    def save_settings(self, payload: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            cfg = _load_config(self.config_path)
            schedule, notifiers, weather, builtin = _normalize_settings(payload, cfg)
            cfg["schedule"] = schedule
            cfg["notifiers"] = notifiers
            cfg["weather"] = weather
            cfg["builtin_events"] = builtin
            self._write_config(cfg)
            qq_official = dict(notifiers["qq_official"])
        # Outside the lock: stopping the old listener can take a few seconds.
        try:
            qq_official_hub.ensure_started(qq_official, self.data_dir)
        except Exception:
            logger.exception("Failed to apply the QQ official bot settings.")
        return {"schedule": schedule, "notifiers": notifiers, "weather": weather, "builtin_events": builtin}

    def get_qq_official_info(self) -> dict[str, Any]:
        """Receiver openids discovered so far, the gateway status, and the state of binding codes."""
        return {
            "contacts": ContactStore(self.data_dir / CONTACTS_FILE).all(),
            "status": qq_official_hub.status,
            "binding_code": qq_official_hub.binding_code(),
            "bindings": qq_official_hub.recent_bindings(),
        }

    def weather_test(self) -> dict[str, Any]:
        """Fetch one live digest so the settings page can verify the API key."""
        with self.lock:
            weather_cfg = dict(_load_config(self.config_path).get("weather") or {})
        return {"ok": True, "block": get_weather_block(weather_cfg)}

    def new_qq_binding_code(self, force: bool = False) -> dict[str, str]:
        return qq_official_hub.new_binding_code(force)

    def add_qq_official_receiver(self, kind: str, openid: str) -> bool:
        """Store an openid bound through the bot. Returns False if it was a receiver already."""
        with self.lock:
            cfg = _load_config(self.config_path)
            section = cfg.setdefault("notifiers", {}).setdefault("qq_official", {})
            field = "group_openids" if kind == "group" else "user_openids"
            targets = split_lines(section.get(field))
            if openid in targets:
                return False
            targets.append(openid)
            section[field] = targets
            self._write_config(cfg)
        return True

    def run_test_push(self) -> dict[str, Any]:
        """Send the test message through every enabled channel, using the saved config."""
        with self.lock:
            cfg = _load_config(self.config_path)
        notifiers_cfg = _notifier_sections(cfg)
        if not any(section.get("enabled") for section in notifiers_cfg.values()):
            raise ValueError("没有已启用的推送渠道，请先启用至少一个渠道并保存。")
        failures: list[tuple[str, str]] = []
        title, summary, plain_body, html_body = build_test_message(datetime.now(_timezone(cfg)))
        try:
            succeeded = dispatch_notifications(
                notifiers_cfg=notifiers_cfg,
                title=title,
                summary=summary,
                plain_body=plain_body,
                html_body=html_body,
                failures=failures,
            )
        except NotificationError:
            succeeded = []  # every enabled channel failed; `failures` has the per-channel reasons
        return {"succeeded": succeeded, "failed": [{"channel": name, "error": message} for name, message in failures]}

    def _write_config(self, cfg: dict[str, Any]) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile("w", encoding="utf-8", dir=self.config_path.parent, delete=False, suffix=".yaml") as handle:
            yaml.safe_dump(cfg, handle, allow_unicode=True, sort_keys=False, default_flow_style=False)
            temp_path = Path(handle.name)
        temp_path.replace(self.config_path)


class _Handler(BaseHTTPRequestHandler):
    server_version = "AnniversaryNotifierUI/2.0"

    @property
    def store(self) -> ConfigStore:
        return self.server.config_store  # type: ignore[attr-defined]

    def _base_path(self) -> str:
        """The gateway prefix this server is mounted under ("" for plain port mode)."""
        return str(getattr(self.server, "base_path", "") or "")

    def _routed_path(self) -> str | None:
        """The request path with the base prefix removed; None when the path is outside it."""
        path = urlparse(self.path).path
        base = self._base_path()
        if not base:
            return path
        if path == base:
            return "/"
        if path.startswith(base + "/"):
            return path[len(base):] or "/"
        return None

    def _redirect_to_base_slash(self) -> None:
        """The bare gateway prefix must land on a trailing slash so relative URLs resolve."""
        self.send_response(308)
        self.send_header("Location", self._base_path() + "/")
        self.send_header("Content-Length", "0")
        self.end_headers()

    def _send_json(self, payload: dict[str, Any], status: HTTPStatus = HTTPStatus.OK) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_static(self, path: str) -> None:
        target = (STATIC_DIR / unquote(path[len("/static/"):])).resolve()
        if not target.is_relative_to(STATIC_DIR.resolve()) or not target.is_file():
            self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)
            return
        body = target.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", _STATIC_TYPES.get(target.suffix.lower(), "application/octet-stream"))
        self.send_header("Content-Length", str(len(body)))
        # Library files carry a version in their URL; our own files must always revalidate.
        self.send_header("Cache-Control", "max-age=86400" if "vendor" in target.parts else "no-cache")
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or 0)
        value = json.loads(self.rfile.read(length).decode("utf-8") or "{}")
        if not isinstance(value, dict):
            raise ValueError("请求体必须是 JSON 对象。")
        return value

    def _drain_body(self) -> None:
        """Consume a request body that is about to be refused.

        Closing the socket with the body still unread makes Windows answer with a
        connection reset instead of delivering the error response.
        """
        try:
            length = int(self.headers.get("Content-Length", "0") or 0)
        except ValueError:
            return
        if 0 < length <= 1 << 20:
            self.rfile.read(length)

    def _host_allowed(self) -> bool:
        """The UI has no login and hands out secrets, so only direct IP/localhost access is served.

        Refusing other hostnames keeps a malicious page from reading this server through DNS rebinding.
        Gateway mode is exempt: requests arrive through fnOS's unified gateway, behind its login.
        """
        if self._base_path():
            return True
        hostname = ""
        try:
            hostname = urlparse("http://" + self.headers.get("Host", "")).hostname or ""
        except ValueError:
            return False
        if hostname == "localhost":
            return True
        try:
            ipaddress.ip_address(hostname)
        except ValueError:
            return False
        return True

    def _write_allowed(self) -> bool:
        """State-changing requests must be same-origin JSON, which cross-site forms cannot produce."""
        origin = self.headers.get("Origin")
        if origin and origin not in (f"http://{self.headers.get('Host', '')}", f"https://{self.headers.get('Host', '')}"):
            return False
        return self.headers.get("Content-Type", "").lower().startswith("application/json")

    def do_GET(self) -> None:  # noqa: N802
        if self._base_path() and urlparse(self.path).path == self._base_path():
            self._redirect_to_base_slash()
            return
        path = self._routed_path()
        if path is None:
            self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)
            return
        if not self._host_allowed():
            self._send_json({"error": "只允许通过本机地址或 IP 直接访问。"}, HTTPStatus.FORBIDDEN)
            return
        if path == "/":
            self._send_static("/static/index.html")
            return
        if path.startswith("/static/"):
            self._send_static(path)
            return
        try:
            if path == "/api/events":
                self._send_json({"events": self.store.list_events()})
            elif path == "/api/settings":
                self._send_json({"settings": self.store.get_settings()})
            elif path == "/api/qq-official":
                self._send_json(self.store.get_qq_official_info())
            else:
                self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)
        except Exception as exc:
            logger.exception("Failed to read from web UI.")
            self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def do_POST(self) -> None:  # noqa: N802
        path = self._routed_path()
        if path is None:
            self._drain_body()
            self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)
            return
        if not (self._host_allowed() and self._write_allowed()):
            self._drain_body()
            self._send_json({"error": "只接受本管理页发出的请求。"}, HTTPStatus.FORBIDDEN)
            return
        if path not in WRITE_PATHS:
            self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)
            return
        try:
            if path == "/api/events":
                self._send_json({"event": self.store.save_event(self._read_json())})
            elif path == "/api/settings":
                self._send_json({"ok": True, "settings": self.store.save_settings(self._read_json())})
            elif path == "/api/qq-binding-code":
                payload = self._read_json()
                self._send_json({"ok": True, "binding_code": self.store.new_qq_binding_code(bool(payload.get("force")))})
            elif path == "/api/weather-test":
                self._read_json()
                self._send_json(self.store.weather_test())
            else:
                self._read_json()
                self._send_json({"ok": True, "result": self.store.run_test_push()})
        except (ValueError, WeatherError) as exc:  # includes malformed JSON
            self._send_json({"error": str(exc)}, HTTPStatus.BAD_REQUEST)
        except Exception as exc:
            logger.exception("Failed to handle %s.", path)
            self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def do_DELETE(self) -> None:  # noqa: N802
        prefix = "/api/events/"
        path = self._routed_path()
        if path is None:
            self._drain_body()
            self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)
            return
        if not (self._host_allowed() and self._write_allowed()):
            self._drain_body()
            self._send_json({"error": "只接受本管理页发出的请求。"}, HTTPStatus.FORBIDDEN)
            return
        if not path.startswith(prefix):
            self._send_json({"error": "Not found"}, HTTPStatus.NOT_FOUND)
            return
        try:
            self.store.delete_event(unquote(path[len(prefix):]))
            self._send_json({"ok": True})
        except KeyError:
            self._send_json({"error": "事件不存在。"}, HTTPStatus.NOT_FOUND)
        except Exception as exc:
            logger.exception("Failed to delete event from web UI.")
            self._send_json({"error": str(exc)}, HTTPStatus.INTERNAL_SERVER_ERROR)

    def log_message(self, fmt: str, *args: Any) -> None:
        logger.info("Web UI %s - %s", self.address_string(), fmt % args)


if hasattr(socket, "AF_UNIX"):  # Windows CPython has no Unix sockets; the NAS (Linux) does

    class _UnixHTTPServer(ThreadingHTTPServer):
        """Serves the same handler over a Unix socket so fnOS's unified gateway can proxy to it."""

        address_family = socket.AF_UNIX

        def server_bind(self) -> None:  # noqa: N802 - skip HTTPServer's fqdn lookup on the path
            sock_path = self.server_address
            try:
                os.unlink(sock_path)
            except FileNotFoundError:
                pass
            socketserver.TCPServer.server_bind(self)

        def server_activate(self) -> None:  # noqa: N802 - the gateway connects as its own user
            super().server_activate()
            try:
                os.chmod(self.server_address, 0o666)
            except OSError:
                pass
else:
    _UnixHTTPServer = None  # type: ignore[assignment,misc]


class WebServer:
    """The management UI: a TCP listener for direct access plus, optionally, a Unix socket
    for fnOS's unified gateway (mobile app / system domain). Both share one config store."""

    def __init__(self, host: str, port: int, config_path: Path, data_dir: Path | None = None,
                 socket_path: str = "", base_path: str = "") -> None:
        base_path = ("/" + base_path.strip("/")) if base_path.strip("/") else ""
        store = ConfigStore(config_path, data_dir)
        # Codes sent to the bot write the same config this page edits, through the same lock.
        qq_official_hub.set_binder(store.add_qq_official_receiver)
        # Menu commands ("生日"/"纪念日"/"倒计时") are answered from the same live config.
        qq_official_hub.set_query_responder(store.build_query_reply)

        self.listeners: list[tuple[Any, threading.Thread, str]] = []
        self.httpd = ThreadingHTTPServer((host, port), _Handler)
        self.httpd.config_store = store  # type: ignore[attr-defined]
        self.httpd.base_path = base_path  # type: ignore[attr-defined]
        self.listeners.append((self.httpd, threading.Thread(target=self.httpd.serve_forever, daemon=True, name="web-ui"),
                               f"http://{host}:{port}"))

        self.gateway_sock = ""
        if socket_path:
            if _UnixHTTPServer is None:
                logger.error("web.socket_path is set but this platform has no Unix sockets; gateway mode skipped.")
            else:
                gateway = _UnixHTTPServer(socket_path, _Handler)
                gateway.config_store = store  # type: ignore[attr-defined]
                gateway.base_path = base_path  # type: ignore[attr-defined]
                self.gateway_sock = socket_path
                self.listeners.append((gateway, threading.Thread(target=gateway.serve_forever, daemon=True, name="web-ui-gw"),
                                       f"unix:{socket_path}"))

    def start(self) -> None:
        for server, thread, _ in self.listeners:
            thread.start()
        for _, _, where in self.listeners:
            logger.info("Web UI listening at %s", where)
        if self._base_path:
            logger.info("Web UI gateway prefix: %s", self._base_path)

    @property
    def _base_path(self) -> str:
        return str(getattr(self.listeners[0][0], "base_path", "") or "") if self.listeners else ""

    def stop(self) -> None:
        qq_official_hub.set_binder(None)
        qq_official_hub.set_query_responder(None)
        for server, thread, _ in self.listeners:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)
        if self.gateway_sock:
            try:
                os.unlink(self.gateway_sock)
            except FileNotFoundError:
                pass


def start_web_server(host: str, port: int, config_path: Path, data_dir: Path | None = None,
                     socket_path: str = "", base_path: str = "") -> WebServer:
    server = WebServer(host, port, config_path, data_dir, socket_path=socket_path, base_path=base_path)
    server.start()
    return server
