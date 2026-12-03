"""Entry point and scheduler for the Anniversary Notifier."""

from __future__ import annotations

import argparse
import logging
import os
import signal
import sys
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import yaml

from app.builtin_events import builtin_events
from app.calendar_calc import (
    EventConfig,
    ReminderMatch,
    build_birthday_burst_messages,
    build_notification_message,
    evaluate_event,
    event_config_from_dict,
)
from app.notifiers import NotificationError, build_test_message, dispatch_notifications, reverse_onebot_hub
from app.qq_official import qq_official_hub
from app.storage import SentHistoryStore
from app.weather import WeatherError, get_weather_block
from app.web_ui import WebServer, start_web_server

logging.basicConfig(
    level=os.environ.get("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(message)s",
)
logger = logging.getLogger("anniversary-notifier")

_STOP_REQUESTED = False

# The birthday countdown burst fired at 00:00 on the birthday itself, on top of the daily push.
MIDNIGHT_BURST_COUNT = 5


def _configure_console_encoding() -> None:
    """Keep CLI output printable on Windows consoles using a legacy code page."""
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is not None:
            reconfigure(encoding="utf-8", errors="replace")


def _handle_signal(signum: int, _frame: Any) -> None:
    global _STOP_REQUESTED
    logger.info("Received signal %s, shutting down gracefully...", signum)
    _STOP_REQUESTED = True


def load_config(config_path: Path) -> dict[str, Any]:
    if not config_path.exists():
        raise FileNotFoundError(
            f"Config file not found: {config_path}. Copy config.example.yaml to config.yaml first."
        )
    data = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("Configuration root must be a YAML mapping.")
    return data


def parse_events(
    cfg: dict[str, Any],
    today: date | None = None,
    include_user: bool = True,
    include_builtin: bool = True,
) -> list[EventConfig]:
    schedule_cfg = cfg.get("schedule", {})
    default_remind = [int(x) for x in schedule_cfg.get("default_remind_days", [7, 3, 1, 0])]
    parsed: list[EventConfig] = []

    if include_user:
        for idx, item in enumerate(cfg.get("events", [])):
            if not item.get("enabled", True):
                continue
            parsed.append(event_config_from_dict(item, default_remind, idx))
    if today is not None and include_builtin:
        parsed.extend(builtin_events(cfg, today))  # holidays / solar terms / notable days
    return parsed


def _reminder_weather_block(cfg: dict[str, Any]) -> str:
    """The weather digest to append below reminder bodies, or "" when disabled or unavailable."""
    weather_cfg = cfg.get("weather") or {}
    if not weather_cfg.get("enabled") or not weather_cfg.get("append_to_reminders", True):
        return ""
    try:
        return get_weather_block(weather_cfg)
    except WeatherError as exc:
        logger.warning("Weather not appended: %s", exc)
        return ""


def run_check(
    cfg: dict[str, Any],
    today: date,
    history_store: SentHistoryStore,
    dry_run: bool = False,
    force: bool = False,
    include_user: bool = True,
    include_builtin: bool = True,
) -> int:
    """Evaluate events for `today` and dispatch notifications. Returns match count.

    The daily schedule calls this twice — once with only the user's own events (at `push_time`)
    and once with only the built-in holidays/terms (at `builtin_push_time`, followed by the
    weather report) — so the two digests land at different times."""
    events = parse_events(cfg, today, include_user=include_user, include_builtin=include_builtin)
    notifiers_cfg = cfg.get("notifiers", {})
    # Weather rides along with the user's own reminders only; builtin runs send it separately right after.
    weather_block = "" if (dry_run or not include_user) else _reminder_weather_block(cfg)

    pending_matches: list[ReminderMatch] = []
    for ev in events:
        for match in evaluate_event(ev, today):
            if not force and history_store.has_sent(match.dedupe_key):
                logger.info("Skipping already sent reminder: %s", match.dedupe_key)
                continue
            pending_matches.append(match)

    if not pending_matches:
        logger.info("No reminders triggered for %s.", today.isoformat())
        return 0

    # Group matches by their target channels so each channel set gets a single tidy digest
    grouped: dict[tuple[str, ...] | None, list[ReminderMatch]] = defaultdict(list)
    for match in pending_matches:
        key = tuple(sorted(match.event.channels)) if match.event.channels else None
        grouped[key].append(match)

    for channel_key, group_matches in grouped.items():
        title, summary, plain_body, html_body = build_notification_message(group_matches, today)
        if weather_block:
            plain_body = f"{plain_body}\n\n{weather_block}"
            html_body = f"{html_body}<br><br>{weather_block}"
        if dry_run:
            print(f"\n[DRY RUN] Target channels: {list(channel_key) if channel_key else 'all enabled'}")
            print(f"Title: {title}")
            print(plain_body)
            continue

        succeeded = dispatch_notifications(
            notifiers_cfg=notifiers_cfg,
            title=title,
            summary=summary,
            plain_body=plain_body,
            html_body=html_body,
            target_channels=list(channel_key) if channel_key else None,
        )
        if succeeded:
            history_store.mark_sent([m.dedupe_key for m in group_matches])
            logger.info(
                "Dispatched %d reminder(s) via %s.",
                len(group_matches),
                ", ".join(succeeded),
            )
        else:
            logger.warning("No enabled channels succeeded; reminders were not marked as sent.")

    return len(pending_matches)


def run_midnight_burst(
    cfg: dict[str, Any],
    today: date,
    history_store: SentHistoryStore,
    dry_run: bool = False,
    count: int = MIDNIGHT_BURST_COUNT,
) -> int:
    """Fire the 00:00 birthday countdown burst for today's birthdays. The daily push is untouched:
    bursts are recorded under their own keys, so the morning reminder still goes out."""
    notifiers_cfg = cfg.get("notifiers", {})
    bursts = 0
    for ev in parse_events(cfg, today):
        if ev.event_type != "birthday":
            continue
        for match in evaluate_event(ev, today):
            if match.days_until != 0:
                continue
            burst_key = f"{ev.event_id}:midnight-burst:{today.isoformat()}"
            if not dry_run and history_store.has_sent(burst_key):
                logger.info("Skipping already sent midnight burst: %s", burst_key)
                continue
            messages = build_birthday_burst_messages(match, count)
            target_channels = list(ev.channels) if ev.channels else None
            if dry_run:
                for title, body in messages:
                    print(f"\n[DRY RUN] Target channels: {target_channels or 'all enabled'}")
                    print(f"Title: {title}")
                    print(body)
                bursts += 1
                continue
            succeeded_any = False
            for title, body in messages:
                try:
                    succeeded = dispatch_notifications(
                        notifiers_cfg=notifiers_cfg,
                        title=title,
                        summary=title,
                        plain_body=body,
                        html_body=f"<p>{body}</p>",
                        target_channels=target_channels,
                    )
                    succeeded_any = succeeded_any or bool(succeeded)
                except NotificationError as exc:
                    logger.error("Midnight burst message failed: %s", exc)
            if succeeded_any:
                history_store.mark_sent([burst_key])
                bursts += 1
                logger.info("Birthday midnight burst sent for '%s' (%d messages).", ev.name, len(messages))
            else:
                logger.warning("Midnight burst for '%s' failed on every channel; not marked as sent.", ev.name)
    if not bursts:
        logger.info("No birthday midnight burst for %s.", today.isoformat())
    return bursts


def run_daily_weather(cfg: dict[str, Any], today: date, history_store: SentHistoryStore, dry_run: bool = False) -> bool:
    """Send the standalone daily weather digest once per day, even when there is nothing to remind."""
    weather_cfg = cfg.get("weather") or {}
    if not (weather_cfg.get("enabled") and weather_cfg.get("send_daily", True)):
        return False
    key = f"weather-report:{today.isoformat()}"
    if history_store.has_sent(key):
        logger.info("Skipping already sent daily weather report.")
        return False
    try:
        block = get_weather_block(weather_cfg)
    except WeatherError as exc:
        logger.warning("Daily weather report skipped: %s", exc)
        return False
    if dry_run:
        print(f"\n[DRY RUN] Daily weather report:\n{block}")
        return True
    try:
        succeeded = dispatch_notifications(
            notifiers_cfg=cfg.get("notifiers", {}),
            title="🌤 今日天气",
            summary="今日天气与出行提示",
            plain_body=block,
            html_body=block.replace("\n", "<br>"),
        )
    except NotificationError as exc:
        logger.error("Daily weather report failed: %s", exc)
        return False
    if succeeded:
        history_store.mark_sent([key])
        logger.info("Daily weather report sent via %s.", ", ".join(succeeded))
        return True
    return False


def send_test_push(cfg: dict[str, Any], tz: ZoneInfo) -> bool:
    """Send a test message to all enabled notification channels. Returns True if at least one succeeded."""
    title, summary, plain_body, html_body = build_test_message(datetime.now(tz))
    try:
        succeeded = dispatch_notifications(
            notifiers_cfg=cfg.get("notifiers", {}),
            title=title,
            summary=summary,
            plain_body=plain_body,
            html_body=html_body,
        )
    except NotificationError as exc:
        logger.error("Test push failed: %s", exc)
        return False
    logger.info("Test push completed via: %s", ", ".join(succeeded) if succeeded else "none")
    return bool(succeeded)


def _next_run_datetime(now: datetime, push_time_str: str) -> datetime:
    hour_str, minute_str = push_time_str.strip().split(":")
    target = now.replace(hour=int(hour_str), minute=int(minute_str), second=0, microsecond=0)
    if target <= now:
        target += timedelta(days=1)
    return target


def _maybe_start_reverse_ws(cfg: dict[str, Any]) -> None:
    qq_cfg = cfg.get("notifiers", {}).get("qq_bot", {})
    if qq_cfg.get("enabled") and str(qq_cfg.get("mode", "forward")).strip().lower() == "reverse":
        reverse_onebot_hub.ensure_started(
            host=str(qq_cfg.get("listen_host", "0.0.0.0")).strip(),
            port=int(qq_cfg.get("listen_port", 8088)),
            access_token=str(qq_cfg.get("access_token", "")).strip(),
        )


def _apply_live_notifiers(cfg: dict[str, Any], data_dir: Path) -> None:
    """Start or stop the channels that need a long-lived listener, following the current config."""
    _maybe_start_reverse_ws(cfg)
    qq_official_hub.ensure_started(cfg.get("notifiers", {}).get("qq_official") or {}, data_dir)


def run_daemon(
    cfg: dict[str, Any],
    config_path: Path,
    history_store: SentHistoryStore,
    tz: ZoneInfo,
    data_dir: Path,
) -> None:
    """Run continuously, executing daily at `schedule.push_time`."""
    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    _apply_live_notifiers(cfg, data_dir)
    web_server: WebServer | None = None

    try:
        web_cfg = cfg.get("web", {})
        # fnOS packages set WEB_SOCKET_PATH in the container, so gateway mode works even when the
        # stored config.yaml predates these fields (an upgraded install keeps its old file).
        socket_path = str(web_cfg.get("socket_path", "") or os.environ.get("WEB_SOCKET_PATH", "")).strip()
        base_path = str(web_cfg.get("base_path", "") or os.environ.get("WEB_BASE_PATH", "")).strip()
        if bool(web_cfg.get("enabled", False)) or socket_path:
            web_server = start_web_server(
                host=str(web_cfg.get("host", "127.0.0.1")).strip(),
                port=int(web_cfg.get("port", 8765)),
                config_path=config_path,
                data_dir=data_dir,
                socket_path=socket_path,
                base_path=base_path,
            )
        schedule_cfg = cfg.get("schedule", {})
        push_time = str(schedule_cfg.get("push_time", "08:30"))
        run_on_startup = bool(schedule_cfg.get("run_on_startup", True))

        if run_on_startup:
            logger.info("Running startup check...")
            try:
                run_check(cfg, datetime.now(tz).date(), history_store)
                run_daily_weather(cfg, datetime.now(tz).date(), history_store)
            except Exception:
                # A failing channel must not take the daemon down before it starts scheduling.
                logger.exception("Error during startup check.")

        while not _STOP_REQUESTED:
            cfg = load_config(config_path)
            _apply_live_notifiers(cfg, data_dir)
            schedule_cfg = cfg.get("schedule", {})
            push_time = str(schedule_cfg.get("push_time", "08:30"))
            builtin_push_time = str(schedule_cfg.get("builtin_push_time", "08:00"))
            burst_enabled = bool(schedule_cfg.get("birthday_midnight_burst", True))

            now = datetime.now(tz)
            kind_labels = {
                "user": "user reminders check",
                "builtin": "builtin reminders + weather check",
                "burst": "birthday midnight burst",
            }
            anchors = [
                ("user", _next_run_datetime(now, push_time)),
                ("builtin", _next_run_datetime(now, builtin_push_time)),
            ]
            if burst_enabled:
                anchors.append(("burst", _next_run_datetime(now, "00:00")))
            anchors.sort(key=lambda item: item[1])
            next_run = anchors[0][1]
            wait_seconds = max(1.0, (next_run - now).total_seconds())
            logger.info("Next %s scheduled at %s (in %.0f seconds).",
                        kind_labels[anchors[0][0]], next_run.isoformat(), wait_seconds)

            # Sleep in short intervals so SIGTERM exits promptly
            while not _STOP_REQUESTED:
                remaining = (next_run - datetime.now(tz)).total_seconds()
                if remaining <= 0:
                    break
                time.sleep(min(30.0, remaining))
                # Pick up listener edits made in the web UI without waiting for the next check.
                try:
                    _apply_live_notifiers(load_config(config_path), data_dir)
                except Exception:
                    logger.exception("Failed to reload config while waiting for the next check.")

            if _STOP_REQUESTED:
                break

            # Everything whose scheduled moment has arrived fires in this wake (ties included).
            try:
                cfg = load_config(config_path)
                now = datetime.now(tz)
                for kind, when in anchors:
                    if when > now:
                        break  # sorted: nothing later is due yet
                    try:
                        if kind == "burst":
                            run_midnight_burst(cfg, now.date(), history_store)
                        elif kind == "user":
                            run_check(cfg, now.date(), history_store, include_builtin=False)
                        else:
                            run_check(cfg, now.date(), history_store, include_user=False)
                            run_daily_weather(cfg, now.date(), history_store)
                    except Exception:
                        logger.exception("Error during scheduled %s.", kind_labels[kind])
            except Exception:
                logger.exception("Error while reloading config for the scheduled run.")
    finally:
        if web_server is not None:
            web_server.stop()
        reverse_onebot_hub.stop()
        qq_official_hub.stop()


def main(argv: list[str] | None = None) -> int:
    _configure_console_encoding()
    parser = argparse.ArgumentParser(description="公历/农历纪念日多渠道推送工具")
    parser.add_argument(
        "--config",
        default=os.environ.get("CONFIG_PATH", "config.yaml"),
        help="配置文件路径 (默认: config.yaml 或环境变量 CONFIG_PATH)",
    )
    parser.add_argument(
        "--data-dir",
        default=os.environ.get("DATA_DIR", "data"),
        help="状态存储目录 (默认: data)",
    )
    parser.add_argument("--once", action="store_true", help="立即执行一次检查并退出")
    parser.add_argument("--dry-run", action="store_true", help="仅模拟输出提醒内容，不实际推送")
    parser.add_argument("--force", action="store_true", help="忽略当日去重记录，强制执行")
    parser.add_argument("--date", help="模拟指定日期 (格式: YYYY-MM-DD)，通常配合 --once --dry-run 使用")
    parser.add_argument("--test-push", action="store_true", help="向所有已启用的推送渠道发送测试消息")
    parser.add_argument("--midnight-burst", action="store_true", help="立即执行一次“生日当天 0 点连发”检查并退出")
    args = parser.parse_args(argv)

    config_path = Path(args.config)
    cfg = load_config(config_path)
    tz_name = str(cfg.get("schedule", {}).get("timezone", "Asia/Shanghai"))
    tz = ZoneInfo(tz_name)
    history_store = SentHistoryStore(Path(args.data_dir) / "sent_history.json")

    if args.test_push:
        return 0 if send_test_push(cfg, tz) else 1

    if args.midnight_burst:
        target_date = date.fromisoformat(args.date) if args.date else datetime.now(tz).date()
        run_midnight_burst(cfg, target_date, history_store, dry_run=args.dry_run)
        return 0

    if args.once or args.dry_run or args.date:
        target_date = date.fromisoformat(args.date) if args.date else datetime.now(tz).date()
        run_check(cfg, target_date, history_store, dry_run=args.dry_run, force=args.force)
        return 0

    run_daemon(cfg, config_path, history_store, tz, Path(args.data_dir))
    return 0


if __name__ == "__main__":
    sys.exit(main())
