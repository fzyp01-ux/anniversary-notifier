"""Calendar calculation utilities for solar, lunar, and countdown events."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, timedelta
from typing import Any, Optional

from lunar_python import Lunar, LunarMonth, LunarYear, Solar

EVENT_TYPES = ("anniversary", "birthday", "countdown")
CALENDARS = ("solar", "lunar")


@dataclass
class EventConfig:
    """Normalized configuration for a single anniversary/birthday/countdown event."""

    event_id: str
    name: str
    event_type: str  # "anniversary" | "birthday" | "countdown"
    calendar: str  # "solar" | "lunar"
    year: Optional[int]
    month: int
    day: int
    is_leap_month: bool
    remind_days: list[int]
    milestone_days: list[int]
    note: str
    channels: Optional[list[str]]


@dataclass
class ReminderMatch:
    """A matched reminder ready to be formatted and pushed."""

    event: EventConfig
    reason: str  # "advance" | "milestone"
    days_until: int
    target_solar_date: date
    target_lunar_text: str
    years_count: Optional[int]
    elapsed_days: Optional[int]
    milestone_value: Optional[int] = None

    @property
    def dedupe_key(self) -> str:
        """Unique key per event, target occurrence, and reminder trigger."""
        if self.reason == "milestone":
            return f"{self.event.event_id}:milestone:{self.milestone_value}"
        return f"{self.event.event_id}:{self.target_solar_date.isoformat()}:d{self.days_until}"


def parse_event_date(raw_date: str) -> tuple[Optional[int], int, int]:
    """Parse 'YYYY-MM-DD' or 'MM-DD' into (year_or_none, month, day)."""
    parts = [p.strip() for p in str(raw_date).split("-")]
    if len(parts) == 3:
        year, month, day = int(parts[0]), int(parts[1]), int(parts[2])
        return year, month, day
    if len(parts) == 2:
        month, day = int(parts[0]), int(parts[1])
        return None, month, day
    raise ValueError(f"Invalid date format '{raw_date}'. Expected YYYY-MM-DD or MM-DD.")


def event_config_from_dict(
    item: dict[str, Any],
    default_remind_days: Optional[list[int]] = None,
    index: int = 0,
) -> EventConfig:
    """Build an EventConfig from one raw `events` entry of config.yaml."""
    name = str(item["name"]).strip()
    event_type = str(item.get("type", "anniversary")).strip().lower()
    calendar = str(item.get("calendar", "solar")).strip().lower()
    if event_type not in EVENT_TYPES:
        raise ValueError(f"Unsupported event type '{event_type}' for '{name}'.")
    if calendar not in CALENDARS:
        raise ValueError(f"Unsupported calendar '{calendar}' for '{name}'.")

    year, month, day = parse_event_date(str(item["date"]))
    raw_channels = item.get("channels")
    return EventConfig(
        event_id=str(item.get("id") or f"ev_{index}_{name}"),
        name=name,
        event_type=event_type,
        calendar=calendar,
        year=year,
        month=month,
        day=day,
        is_leap_month=bool(item.get("is_leap_month", False)),
        remind_days=[int(x) for x in item.get("remind_days", default_remind_days if default_remind_days is not None else [7, 3, 1, 0])],
        milestone_days=[int(x) for x in item.get("milestone_days", [])],
        note=str(item.get("note", "")).strip(),
        channels=[str(c).strip() for c in raw_channels] if raw_channels else None,
    )


def _days_in_solar_month(year: int, month: int) -> int:
    if month == 12:
        return 31
    return (date(year, month + 1, 1) - date(year, month, 1)).days


def _solar_occurrence_for_year(year: int, month: int, day: int) -> date:
    max_day = _days_in_solar_month(year, month)
    return date(year, month, min(day, max_day))


def _lunar_to_solar_date(lunar_year: int, month: int, day: int, is_leap_month: bool) -> date:
    """Convert a lunar Y-M-D to a Python date, handling leap months and 29/30-day months."""
    target_month = month
    if is_leap_month:
        leap_month = LunarYear.fromYear(lunar_year).getLeapMonth()
        if leap_month == month:
            target_month = -month

    lunar_month_obj = LunarMonth.fromYm(lunar_year, target_month)
    max_day = lunar_month_obj.getDayCount()
    actual_day = min(day, max_day)
    solar = Lunar.fromYmd(lunar_year, target_month, actual_day).getSolar()
    return date(solar.getYear(), solar.getMonth(), solar.getDay())


def _format_lunar_date(solar_date: date) -> str:
    lunar = Solar.fromYmd(solar_date.year, solar_date.month, solar_date.day).getLunar()
    month_in_chinese = lunar.getMonthInChinese()
    day_in_chinese = lunar.getDayInChinese()
    return f"农历{month_in_chinese}月{day_in_chinese}"


def _next_occurrence(event: EventConfig, today: date) -> tuple[date, Optional[int]]:
    """Find the next solar date >= today for an event and its year count if known."""
    if event.event_type == "countdown":
        if event.year is None:
            raise ValueError(f"Countdown event '{event.name}' requires a full YYYY-MM-DD date.")
        if event.calendar == "lunar":
            target = _lunar_to_solar_date(event.year, event.month, event.day, event.is_leap_month)
        else:
            target = _solar_occurrence_for_year(event.year, event.month, event.day)
        return target, None

    if event.calendar == "solar":
        for candidate_year in (today.year, today.year + 1):
            candidate = _solar_occurrence_for_year(candidate_year, event.month, event.day)
            if candidate >= today:
                years_count = (candidate_year - event.year) if event.year is not None else None
                return candidate, years_count

    # Lunar repeating event: check lunar years around today's lunar year
    today_lunar = Solar.fromYmd(today.year, today.month, today.day).getLunar()
    base_lunar_year = today_lunar.getYear()
    for candidate_lunar_year in (base_lunar_year - 1, base_lunar_year, base_lunar_year + 1, base_lunar_year + 2):
        candidate = _lunar_to_solar_date(candidate_lunar_year, event.month, event.day, event.is_leap_month)
        if candidate >= today:
            years_count = (candidate_lunar_year - event.year) if event.year is not None else None
            return candidate, years_count

    raise RuntimeError(f"Failed to compute next occurrence for event '{event.name}'.")


def next_occurrence_info(event: EventConfig, today: date) -> tuple[date, int]:
    """Return the next occurrence date and the days until it (negative once a countdown has passed)."""
    target_date, _ = _next_occurrence(event, today)
    return target_date, (target_date - today).days


def _origin_solar_date(event: EventConfig) -> Optional[date]:
    if event.year is None:
        return None
    if event.calendar == "lunar":
        return _lunar_to_solar_date(event.year, event.month, event.day, event.is_leap_month)
    return _solar_occurrence_for_year(event.year, event.month, event.day)


def evaluate_event(event: EventConfig, today: date) -> list[ReminderMatch]:
    """Evaluate an event against `today` and return any triggered reminders."""
    target_date, years_count = _next_occurrence(event, today)
    days_until = (target_date - today).days

    origin_date = _origin_solar_date(event)
    elapsed_days: Optional[int] = None
    if origin_date is not None and today >= origin_date:
        # Inclusive day count (start day = 第1天, or difference; store exact diff and render clearly)
        elapsed_days = (today - origin_date).days

    target_lunar_text = _format_lunar_date(target_date)
    matches: list[ReminderMatch] = []

    if days_until in event.remind_days:
        matches.append(
            ReminderMatch(
                event=event,
                reason="advance",
                days_until=days_until,
                target_solar_date=target_date,
                target_lunar_text=target_lunar_text,
                years_count=years_count,
                elapsed_days=elapsed_days,
            )
        )

    if event.milestone_days and elapsed_days is not None and elapsed_days > 0:
        # Support both exact diff (e.g. 100 days after start) or 1-based inclusive count
        # We check exact diff (today - origin_date).days == m
        if elapsed_days in event.milestone_days:
            matches.append(
                ReminderMatch(
                    event=event,
                    reason="milestone",
                    days_until=days_until,
                    target_solar_date=target_date,
                    target_lunar_text=target_lunar_text,
                    years_count=years_count,
                    elapsed_days=elapsed_days,
                    milestone_value=elapsed_days,
                )
            )

    return matches


def progress_info(event: EventConfig, today: date) -> dict[str, Any]:
    """Display facts for the events page: countdown plus the positive numbers people care about —
    elapsed days for anniversaries, the current age for birthdays. Unknown values are None."""
    target_date, years_count = _next_occurrence(event, today)
    days_until = (target_date - today).days
    origin = _origin_solar_date(event)
    elapsed_days = (today - origin).days if origin is not None and today >= origin else None
    age_now: Optional[int] = None
    if event.event_type == "birthday" and years_count is not None:
        age_now = years_count if days_until <= 0 else years_count - 1
    return {
        "next_date": target_date.isoformat(),
        "days_until": days_until,
        "elapsed_days": elapsed_days,
        "age_now": age_now,
        "years_next": years_count,
    }


def summarize_event(event: EventConfig, today: date) -> str:
    """Compact one-line listing for on-demand queries (e.g. the QQ bot menu commands)."""
    target_date, years_count = _next_occurrence(event, today)
    days_until = (target_date - today).days
    cal_label = "农历" if event.calendar == "lunar" else "公历"

    if days_until > 1:
        when_text = f"还有 {days_until} 天"
    elif days_until == 1:
        when_text = "就在明天"
    elif days_until == 0:
        when_text = "就是今天"
    else:  # a countdown whose date has passed
        when_text = f"已过去 {-days_until} 天"

    if event.event_type == "countdown":
        return f"⏳ {event.name}（{cal_label} {event.year}-{event.month:02d}-{event.day:02d}）：{when_text}"

    if event.event_type == "birthday":
        # The age they turn at the next birthday, and the one they are now.
        suffix = f"（现 {years_count - 1} 岁，下次 {years_count} 岁）" if years_count and days_until > 0 else (
            f"（{years_count} 岁生日）" if years_count else "")
        return f"🎂 {event.name}（{cal_label} {event.month:02d}-{event.day:02d}）：{target_date.isoformat()}，{when_text}{suffix}"

    suffix = f"（{years_count} 周年）" if years_count is not None and years_count > 0 else ""
    origin = _origin_solar_date(event)
    elapsed = f"，已 {(today - origin).days} 天" if origin is not None and today >= origin else ""
    return f"💖 {event.name}（{cal_label} {event.month:02d}-{event.day:02d}）：{target_date.isoformat()}，{when_text}{suffix}{elapsed}"


def build_birthday_burst_messages(match: ReminderMatch, count: int = 5) -> list[tuple[str, str]]:
    """The (title, body) pairs fired at 00:00 on the birthday itself: a countdown, then the finale."""
    ev = match.event
    age = f"（{match.years_count} 岁）" if match.years_count else ""
    header = f"今天（{match.target_solar_date.isoformat()}）是「{ev.name}」的生日{age}"
    messages: list[tuple[str, str]] = []
    for index in range(1, count + 1):
        if index == count:
            body = f"🎂 生日快乐！\n\n{header}\n\n现在就去送上祝福吧！🎉🎉🎉"
            if ev.note:
                body += f"\n📝 {ev.note}"
            messages.append((f"🎂 生日快乐：{ev.name}", body))
        else:
            remaining = count - index + 1
            body = f"🥳 生日倒计时 {remaining}！\n\n{header}\n\n（第 {index}/{count} 条提醒）"
            messages.append((f"🥳 生日倒计时 {remaining}：{ev.name}", body))
    return messages


def format_reminder_text(match: ReminderMatch) -> str:
    """Render a single reminder match into a readable Chinese text block."""
    ev = match.event
    cal_label = "农历" if ev.calendar == "lunar" else "公历"

    if match.reason == "milestone":
        header = f"🎉 【百日/里程碑】{ev.name} 第 {match.milestone_value} 天！"
        lines = [
            header,
            f"📅 下次纪念日：{match.target_solar_date.isoformat()}（{match.target_lunar_text}）",
            f"⏳ 距离下次周年还有：{match.days_until} 天",
        ]
    else:
        if match.days_until == 0:
            when_text = "就是今天！"
            icon = "🎂" if ev.event_type == "birthday" else "💖"
        elif match.days_until == 1:
            when_text = "就在明天（还有 1 天）"
            icon = "⏰"
        else:
            when_text = f"还有 {match.days_until} 天"
            icon = "📌"

        suffix = ""
        if match.years_count is not None and match.years_count > 0:
            if ev.event_type == "birthday":
                suffix = f"（{match.years_count} 岁生日）"
            elif ev.event_type == "anniversary":
                suffix = f"（{match.years_count} 周年）"

        lines = [
            f"{icon} 【{ev.name}】{when_text}{suffix}",
            f"📅 日期：{match.target_solar_date.isoformat()}（{match.target_lunar_text}｜按{cal_label}计算）",
        ]
        if ev.event_type == "anniversary" and match.elapsed_days is not None:
            lines.append(f"✨ 截至今天已走过：{match.elapsed_days} 天（第 {match.elapsed_days + 1} 天）")

    if ev.note:
        lines.append(f"📝 备注：{ev.note}")

    return "\n".join(lines)


def build_notification_message(matches: list[ReminderMatch], today: date) -> tuple[str, str, str, str]:
    """Build (title, summary, plain_text_body, html_body) from matched reminders."""
    today_lunar = _format_lunar_date(today)
    urgent_count = sum(1 for m in matches if m.days_until == 0 or m.reason == "milestone")

    if len(matches) == 1:
        m = matches[0]
        if m.reason == "milestone":
            title = f"🎉 {m.event.name} 第 {m.milestone_value} 天纪念"
        elif m.days_until == 0:
            title = f"🎉 今天是【{m.event.name}】！"
        else:
            title = f"📅 提醒：{m.event.name}（还有 {m.days_until} 天）"
    else:
        if urgent_count > 0:
            title = f"🎉 今日有 {len(matches)} 条纪念日提醒（含当天/里程碑）"
        else:
            title = f"📅 纪念日提醒：共 {len(matches)} 条即将到来"

    summary = title
    blocks = [format_reminder_text(m) for m in matches]
    header = f"📆 今天是 {today.isoformat()}（{today_lunar}）\n" + "=" * 24
    plain_body = header + "\n\n" + "\n\n".join(blocks)

    html_blocks = "".join(
        "<div style='padding:12px 14px;margin:10px 0;border-left:4px solid #ff6b81;"
        "background:#fff9fa;border-radius:6px;line-height:1.7;'>"
        + "<br>".join(format_reminder_text(m).splitlines())
        + "</div>"
        for m in matches
    )
    html_body = (
        "<div style='font-family:-apple-system,BlinkMacSystemFont,Segoe UI,Roboto,sans-serif;"
        "max-width:600px;margin:0 auto;color:#222;'>"
        f"<h2 style='margin-bottom:6px;'>{title}</h2>"
        f"<p style='color:#666;margin-top:0;'>📆 今天是 {today.isoformat()}（{today_lunar}）</p>"
        f"{html_blocks}"
        "</div>"
    )
    return title, summary, plain_body, html_body
