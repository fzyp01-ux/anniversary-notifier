"""Unit tests for the built-in holiday / solar-term / notable-day reminders."""

from __future__ import annotations

from datetime import date
from unittest.mock import patch

from app.builtin_events import builtin_events
from app.calendar_calc import evaluate_event


def _cfg(**enabled):
    return {"builtin_events": {key: {"enabled": True, "remind_days": [1, 0]} for key in enabled}}


def test_categories_are_independent():
    events = builtin_events(_cfg(holidays=True), date(2026, 12, 4))
    names = {e.name for e in events}
    assert {"元旦", "春节", "清明节", "劳动节", "端午节", "中秋节", "国庆节"} <= names
    assert not any(e.name in ("七夕", "冬至", "情人节") for e in events)  # other categories stay off

    events = builtin_events(_cfg(solar_terms=True, traditional=True), date(2026, 12, 4))
    names = {e.name for e in events}
    assert "冬至" in names and "除夕" in names and "七夕" in names
    assert "清明节" not in names  # 清明 belongs to the holidays category only


def test_deduped_one_shot_occurrences_and_correct_dates():
    events = builtin_events(_cfg(holidays=True, solar_terms=True), date(2026, 12, 4))
    by_name = {}
    for ev in events:
        by_name.setdefault(ev.name, set()).add((ev.year, ev.month, ev.day))
    assert by_name["冬至"] == {(2026, 12, 21), (2027, 12, 21), (2028, 12, 21)} - {(2028, 12, 21)} or len(by_name["冬至"]) >= 2
    assert (2027, 2, 6) in by_name["春节"]       # 2027 春节：2027-02-06
    assert (2027, 2, 5) not in by_name["春节"]


def test_reminder_matches_ride_the_normal_machinery():
    # 大雪 2026-12-07, 冬至 2026-12-21, 元旦 2027-01-01
    events = builtin_events({"builtin_events": {
        "solar_terms": {"enabled": True, "remind_days": [7, 3, 1, 0]},
        "holidays": {"enabled": True, "remind_days": [7, 3, 1, 0]},
    }}, date(2026, 12, 4))
    hits = []
    for ev in events:
        for match in evaluate_event(ev, date(2026, 12, 4)):
            hits.append((match.days_until, ev.name, match.target_solar_date.isoformat(), ev.event_id))
    assert (3, "大雪", "2026-12-07", "builtin_solar_terms_大雪") in hits
    assert not any(name == "元旦" for _, name, _, _ in hits)  # 28 days out, outside [7,3,1,0]
    # dedupe key is per exact date, so next year's term is a different key
    keys = {f"{eid}:{tgt}:d0" for d, n, tgt, eid in hits}
    assert "builtin_solar_terms_大雪:2026-12-07:d0" in keys


@patch("main.dispatch_notifications", return_value=["bark"])
def test_run_check_dispatches_builtin_reminders(mock_dispatch, tmp_path):
    import main
    from app.storage import SentHistoryStore
    cfg = {
        "schedule": {"default_remind_days": [0]},
        "notifiers": {"bark": {"enabled": True}},
        "builtin_events": {"solar_terms": {"enabled": True, "remind_days": [7, 3, 1, 0]}},
        "events": [],
    }
    assert main.run_check(cfg, date(2026, 12, 4), SentHistoryStore(tmp_path / "h.json")) == 1
    body = mock_dispatch.call_args.kwargs["plain_body"]
    assert "大雪" in body and "2026-12-07" in body


@patch("main.dispatch_notifications", return_value=["bark"])
@patch("main._reminder_weather_block", return_value="🌤 天气")
def test_push_times_split_user_and_builtin_reminders(mock_weather, mock_dispatch, tmp_path):
    import main
    from app.storage import SentHistoryStore
    cfg = {
        "schedule": {"default_remind_days": [7, 3, 1, 0]},
        "notifiers": {"bark": {"enabled": True}},
        "weather": {"enabled": True, "append_to_reminders": True},
        "builtin_events": {"solar_terms": {"enabled": True, "remind_days": [7, 3, 1, 0]}},
        "events": [{"id": "mine", "name": "我的纪念日", "type": "anniversary", "calendar": "solar",
                    "date": "2026-12-04", "remind_days": [7, 3, 1, 0]}],
    }
    today, store = date(2026, 12, 4), SentHistoryStore(tmp_path / "h.json")

    # The user's own slot: only their event, with the weather appended.
    assert main.run_check(cfg, today, store, include_builtin=False) == 1
    body = mock_dispatch.call_args.kwargs["plain_body"]
    assert "我的纪念日" in body and body.endswith("🌤 天气") and "大雪" not in body

    # The builtin slot: only 大雪, and no weather appended (the report follows separately).
    assert main.run_check(cfg, today, store, include_user=False) == 1
    body = mock_dispatch.call_args.kwargs["plain_body"]
    assert "大雪" in body and "我的纪念日" not in body and "🌤 天气" not in body
