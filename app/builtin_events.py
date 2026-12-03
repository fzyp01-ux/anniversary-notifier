"""Built-in reminder sources: legal holidays, the 24 solar terms, and notable days.

They are injected into the daily check as one-shot (countdown) events with stable ids, so they
ride the existing reminder / dedupe / dispatch machinery without touching the user's own event
list, the management page, or the QQ queries. Categories switch on and off individually.
"""

from __future__ import annotations

from datetime import date, timedelta
from typing import Any, Iterator

from lunar_python import Lunar, Solar

from app.calendar_calc import EventConfig

CATEGORIES = ("holidays", "solar_terms", "traditional", "modern")
CATEGORY_LABELS = {
    "holidays": "法定节假日",
    "solar_terms": "二十四节气",
    "traditional": "传统节日",
    "modern": "现代节日",
}
DEFAULT_REMIND_DAYS = {
    "holidays": [1, 0],
    "solar_terms": [0],
    "traditional": [1, 0],
    "modern": [3, 0],
}

# (month, day, name, category, note) — fixed solar dates
FIXED_SOLAR = (
    (1, 1, "元旦", "holidays", "法定节假日"),
    (2, 14, "情人节", "modern", ""),
    (3, 8, "妇女节", "modern", ""),
    (5, 1, "劳动节", "holidays", "法定节假日"),
    (5, 4, "青年节", "modern", ""),
    (6, 1, "儿童节", "modern", ""),
    (6, 18, "618 购物节", "modern", ""),
    (9, 1, "教师节", "modern", ""),
    (10, 1, "国庆节", "holidays", "法定节假日"),
    (11, 11, "双十一", "modern", ""),
    (12, 12, "双十二", "modern", ""),
    (12, 25, "圣诞节", "modern", ""),
)

# (lunar month, lunar day, name, category, note) — fixed lunar dates
LUNAR_FIXED = (
    (1, 1, "春节", "holidays", "农历正月初一 · 法定节假日"),
    (1, 15, "元宵节", "traditional", "农历正月十五"),
    (5, 5, "端午节", "holidays", "农历五月初五 · 法定节假日"),
    (7, 7, "七夕", "traditional", "农历七月初七"),
    (8, 15, "中秋节", "holidays", "农历八月十五 · 法定节假日"),
    (9, 9, "重阳节", "traditional", "农历九月初九 · 敬老节"),
    (12, 8, "腊八节", "traditional", "农历腊月初八"),
    (12, 23, "小年", "traditional", "农历腊月廿三（南方多为廿四）"),
)

# (month, nth, weekday, name, note) — weekday rules; weekday: Mon=0 … Sun=6
WEEKDAY_RULES = (
    (5, 2, 6, "母亲节", "5 月第二个周日"),
    (6, 3, 6, "父亲节", "6 月第三个周日"),
    (11, 4, 3, "感恩节", "11 月第四个周四"),
)

SOLAR_TERM_NAMES = (
    "立春", "雨水", "惊蛰", "春分", "清明", "谷雨", "立夏", "小满", "芒种", "夏至",
    "小暑", "大暑", "立秋", "处暑", "白露", "秋分", "寒露", "霜降", "立冬", "小雪",
    "大雪", "冬至", "小寒", "大寒",
)
# 清明 doubles as a legal holiday, so it is delivered by the holidays category only.
SOLAR_TERM_SKIP = {"清明"}


def _solar_term_table(year: int) -> dict[str, date]:
    """Chinese name -> solar date, for every term of `year` (queried mid-year for full coverage)."""
    lunar = Solar.fromYmd(year, 6, 1).getLunar()
    table: dict[str, date] = {}
    for name, solar in lunar.getJieQiTable().items():
        if "_" in name or name not in SOLAR_TERM_NAMES:
            continue  # the table also carries pinyin keys
        table.setdefault(name, date(solar.getYear(), solar.getMonth(), solar.getDay()))
    return table


def _lunar_to_solar(year: int, month: int, day: int) -> date:
    solar = Lunar.fromYmd(year, month, day).getSolar()
    return date(solar.getYear(), solar.getMonth(), solar.getDay())


def _nth_weekday(year: int, month: int, nth: int, weekday: int) -> date:
    first = date(year, month, 1)
    offset = (weekday - first.weekday()) % 7
    return first + timedelta(days=offset + 7 * (nth - 1))


def _occurrences(category: str, today: date) -> Iterator[tuple[int, int, int, str, str]]:
    """Concrete (year, month, day, name, note) dates for one category, this year and next."""
    years = (today.year, today.year + 1)
    term_tables = {year: _solar_term_table(year) for year in years}

    for month, day, name, cat, note in FIXED_SOLAR:
        if cat == category:
            for year in years:
                yield year, month, day, name, note

    for month, day, name, cat, note in LUNAR_FIXED:
        if cat == category:
            for year in years:
                solar = _lunar_to_solar(year, month, day)
                yield solar.year, solar.month, solar.day, name, note

    if category == "holidays":
        qingming = term_tables[today.year].get("清明")
        if qingming:
            yield qingming.year, qingming.month, qingming.day, "清明节", "节气 · 法定节假日"

    if category == "traditional":
        # 除夕: the day before next year's Spring Festival
        for year in years:
            spring = _lunar_to_solar(year + 1, 1, 1)
            eve = spring - timedelta(days=1)
            if eve.year in years:
                yield eve.year, eve.month, eve.day, "除夕", "农历岁末最后一天 · 年夜饭"

    if category == "modern":
        for month, nth, weekday, name, note in WEEKDAY_RULES:
            for year in years:
                target = _nth_weekday(year, month, nth, weekday)
                yield target.year, target.month, target.day, name, note

    if category == "solar_terms":
        seen: set[tuple[str, date]] = set()
        for year in years:
            for name, target in term_tables[year].items():
                if name in SOLAR_TERM_SKIP or (name, target) in seen:
                    continue
                seen.add((name, target))
                yield target.year, target.month, target.day, name, "二十四节气"


def builtin_events(cfg: dict[str, Any], today: date) -> list[EventConfig]:
    """The enabled built-in occurrences as one-shot events for the daily check."""
    builtin_cfg = cfg.get("builtin_events") or {}
    events: list[EventConfig] = []
    for category in CATEGORIES:
        cat_cfg = builtin_cfg.get(category) or {}
        if not cat_cfg.get("enabled", False):
            continue
        remind_days = [int(x) for x in (cat_cfg.get("remind_days") or DEFAULT_REMIND_DAYS[category])]
        for year, month, day, name, note in _occurrences(category, today):
            events.append(EventConfig(
                event_id=f"builtin_{category}_{name}",
                name=name,
                event_type="countdown",  # one-shot: the generated date is the exact occurrence
                calendar="solar",
                year=year,
                month=month,
                day=day,
                is_leap_month=False,
                remind_days=remind_days,
                milestone_days=[],
                note=note,
                channels=None,
            ))
    return events
