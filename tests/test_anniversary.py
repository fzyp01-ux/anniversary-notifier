"""Unit tests for calendar calculation, deduplication storage, and notifiers."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from lunar_python import Solar

from app.calendar_calc import (
    EventConfig,
    build_birthday_burst_messages,
    build_notification_message,
    evaluate_event,
    parse_event_date,
    progress_info,
    summarize_event,
)
from app.notifiers import NotificationError, dispatch_notifications, send_wechat_test
from app.storage import SentHistoryStore
from main import run_check, run_midnight_burst


def test_parse_event_date():
    assert parse_event_date("2022-05-20") == (2022, 5, 20)
    assert parse_event_date("05-20") == (None, 5, 20)


def _event(**overrides):
    base = dict(
        event_id="e", name="事件", event_type="anniversary", calendar="solar",
        year=2020, month=5, day=20, is_leap_month=False,
        remind_days=[0], milestone_days=[], note="", channels=None,
    )
    base.update(overrides)
    return EventConfig(**base)


def test_summarize_event_one_line_listings():
    # Lunar birthday: next date, days left, current age and the age it turns
    text = summarize_event(_event(event_type="birthday", calendar="lunar", year=1970, month=11, day=8, name="妈妈生日"),
                           date(2026, 12, 3))
    assert text.startswith("🎂 妈妈生日（农历 11-08）：")
    assert "，还有 " in text and text.rstrip().endswith("岁）")

    # Solar anniversary: 周年 count plus the positive elapsed-day count
    text = summarize_event(_event(name="结婚纪念日", year=2022), date(2027, 5, 20))
    assert text == "💖 结婚纪念日（公历 05-20）：2027-05-20，就是今天（5 周年），已 1826 天"
    text = summarize_event(_event(name="结婚纪念日", year=2022), date(2026, 12, 4))
    assert text.endswith(f"，已 {(date(2026, 12, 4) - date(2022, 5, 20)).days} 天")

    # Birthday on the very day shows the new age
    text = summarize_event(_event(event_type="birthday", name="小明", year=1996, month=10, day=15), date(2026, 10, 15))
    assert "（30 岁生日）" in text

    # Countdown shows its own target date; a passed one says so
    text = summarize_event(_event(event_type="countdown", name="云南旅行", year=2027, month=5, day=1), date(2026, 12, 3))
    assert text.startswith("⏳ 云南旅行（公历 2027-05-01）：还有 ")
    text = summarize_event(_event(event_type="countdown", name="考试", year=2026, month=1, day=1), date(2026, 12, 3))
    assert text.startswith("⏳ 考试（公历 2026-01-01）：已过去 ")


def test_solar_anniversary_advance_and_milestone():
    ev = EventConfig(
        event_id="love",
        name="恋爱纪念日",
        event_type="anniversary",
        calendar="solar",
        year=2020,
        month=5,
        day=20,
        is_leap_month=False,
        remind_days=[7, 3, 0],
        milestone_days=[100],
        note="买花",
        channels=None,
    )
    # 3 days before 2026-05-20
    matches = evaluate_event(ev, date(2026, 5, 17))
    assert len(matches) == 1
    assert matches[0].days_until == 3
    assert matches[0].years_count == 6
    assert matches[0].reason == "advance"

    # Exactly 100 days after 2020-05-20 is 2020-08-28
    m_100 = evaluate_event(ev, date(2020, 8, 28))
    assert any(m.reason == "milestone" and m.milestone_value == 100 for m in m_100)


def test_solar_feb29_fallback_in_non_leap_year():
    ev = EventConfig(
        event_id="leap_bday",
        name="四年一次生日",
        event_type="birthday",
        calendar="solar",
        year=2000,
        month=2,
        day=29,
        is_leap_month=False,
        remind_days=[0],
        milestone_days=[],
        note="",
        channels=None,
    )
    matches = evaluate_event(ev, date(2026, 2, 28))
    assert len(matches) == 1
    assert matches[0].target_solar_date == date(2026, 2, 28)
    assert matches[0].years_count == 26


def test_lunar_birthday_and_advance_reminder():
    # 2026-12-03 is Lunar 2026-10-25
    ev = EventConfig(
        event_id="mom",
        name="妈妈生日",
        event_type="birthday",
        calendar="lunar",
        year=1970,
        month=10,
        day=25,
        is_leap_month=False,
        remind_days=[3, 0],
        milestone_days=[],
        note="买蛋糕",
        channels=None,
    )
    # On the exact day
    matches_today = evaluate_event(ev, date(2026, 12, 3))
    assert len(matches_today) == 1
    assert matches_today[0].days_until == 0
    assert matches_today[0].years_count == 56

    # 3 days earlier: 2026-11-30
    matches_3d = evaluate_event(ev, date(2026, 11, 30))
    assert len(matches_3d) == 1
    assert matches_3d[0].days_until == 3


def test_lunar_30th_fallback_to_29th_in_small_month():
    # Lunar 2026 month 12 has 29 days; a birthday on 腊月三十 should fall back to 腊月廿九
    ev = EventConfig(
        event_id="new_years_eve",
        name="除夕生日",
        event_type="birthday",
        calendar="lunar",
        year=1990,
        month=12,
        day=30,
        is_leap_month=False,
        remind_days=[0],
        milestone_days=[],
        note="",
        channels=None,
    )
    expected_solar = Solar.fromYmd(2027, 2, 5).getLunar()
    assert expected_solar.getYear() == 2026
    assert expected_solar.getMonth() == 12
    assert expected_solar.getDay() == 29

    matches = evaluate_event(ev, date(2027, 2, 5))
    assert len(matches) == 1
    assert matches[0].days_until == 0


def test_lunar_leap_month_handling():
    # 2025 has leap month 6; 2025 leap 6/15 corresponds to 2025-08-08
    ev = EventConfig(
        event_id="leap_lunar",
        name="闰月生日",
        event_type="birthday",
        calendar="lunar",
        year=1995,
        month=6,
        day=15,
        is_leap_month=True,
        remind_days=[0],
        milestone_days=[],
        note="",
        channels=None,
    )
    matches = evaluate_event(ev, date(2025, 8, 8))
    assert len(matches) == 1
    assert matches[0].target_solar_date == date(2025, 8, 8)


def test_countdown_event():
    ev = EventConfig(
        event_id="trip",
        name="出行",
        event_type="countdown",
        calendar="solar",
        year=2027,
        month=1,
        day=10,
        is_leap_month=False,
        remind_days=[5, 0],
        milestone_days=[],
        note="",
        channels=None,
    )
    matches = evaluate_event(ev, date(2027, 1, 5))
    assert len(matches) == 1
    assert matches[0].days_until == 5
    assert matches[0].years_count is None


def test_build_message_and_history_store(tmp_path: Path):
    ev = EventConfig(
        event_id="anniv",
        name="结婚纪念日",
        event_type="anniversary",
        calendar="solar",
        year=2022,
        month=5,
        day=20,
        is_leap_month=False,
        remind_days=[0],
        milestone_days=[],
        note="约会",
        channels=None,
    )
    matches = evaluate_event(ev, date(2026, 5, 20))
    title, summary, plain_body, html_body = build_notification_message(matches, date(2026, 5, 20))
    assert "结婚纪念日" in title
    assert "4 周年" in plain_body
    assert "约会" in html_body

    store_file = tmp_path / "sent_history.json"
    store = SentHistoryStore(store_file)
    key = matches[0].dedupe_key
    assert not store.has_sent(key)
    store.mark_sent([key])

    reloaded = SentHistoryStore(store_file)
    assert reloaded.has_sent(key)


@patch("app.notifiers.smtplib.SMTP_SSL")
@patch("app.notifiers.requests.post")
def test_dispatch_all_three_channels_and_run_check_dedupe(mock_post, mock_smtp_ssl, tmp_path: Path):
    mock_resp = MagicMock()
    mock_resp.json.side_effect = [
        {"code": 1000, "msg": "ok"},  # WxPusher
        {"code": 200, "message": "success"},  # Bark
        {"code": 200, "message": "success"},  # Bark 2nd key
    ]
    mock_post.return_value = mock_resp

    smtp_instance = MagicMock()
    mock_smtp_ssl.return_value.__enter__.return_value = smtp_instance

    notifiers_cfg = {
        "wxpusher": {
            "enabled": True,
            "app_token": "AT_test",
            "uids": ["UID_1"],
            "content_type": 1,
        },
        "email": {
            "enabled": True,
            "smtp_host": "smtp.qq.com",
            "smtp_port": 465,
            "use_ssl": True,
            "username": "a@qq.com",
            "password": "secret",
            "sender": "a@qq.com",
            "receivers": ["b@qq.com"],
        },
        "bark": {
            "enabled": True,
            "server_url": "https://api.day.app",
            "device_keys": ["k1", "k2"],
            "group": "纪念日",
        },
    }

    succeeded = dispatch_notifications(
        notifiers_cfg=notifiers_cfg,
        title="测试标题",
        summary="测试摘要",
        plain_body="测试正文",
        html_body="<p>测试正文</p>",
    )
    assert succeeded == ["wxpusher", "email", "bark"]
    assert mock_post.call_count == 3
    smtp_instance.login.assert_called_once_with("a@qq.com", "secret")
    smtp_instance.sendmail.assert_called_once()

    # Now verify run_check deduplication with real SentHistoryStore
    mock_post.reset_mock()
    mock_post.side_effect = None
    mock_resp2 = MagicMock()
    mock_resp2.json.return_value = {"code": 1000}
    mock_post.return_value = mock_resp2

    cfg = {
        "schedule": {"default_remind_days": [0]},
        "notifiers": {
            "wxpusher": {"enabled": True, "app_token": "AT_test", "uids": ["UID_1"]},
        },
        "events": [
            {
                "id": "e1",
                "name": "纪念日",
                "type": "anniversary",
                "calendar": "solar",
                "date": "2020-12-03",
            }
        ],
    }
    store = SentHistoryStore(tmp_path / "history.json")
    assert run_check(cfg, date(2026, 12, 3), store) == 1
    assert mock_post.call_count == 1
    # Second run on same day should skip due to dedupe
    assert run_check(cfg, date(2026, 12, 3), store) == 0
    assert mock_post.call_count == 1


@patch("app.notifiers.requests.post")
def test_bark_error_surfaces_server_message(mock_post):
    """A Bark HTTP 400 with a JSON body must report the server's message, not just the status."""
    from app.notifiers import send_bark

    mock_resp = MagicMock()
    mock_resp.ok = False
    mock_resp.status_code = 400
    mock_resp.text = '{"code":400,"message":"failed to get device token"}'
    mock_resp.json.return_value = {"code": 400, "message": "failed to get [abc123] device token from database"}
    mock_post.return_value = mock_resp

    with pytest.raises(RuntimeError, match="failed to get .* device token"):
        send_bark({"server_url": "https://bark.example.com", "device_keys": ["abc123def"]}, "t", "b")


def _wx_resp(payload: dict) -> MagicMock:
    resp = MagicMock()
    resp.json.return_value = payload
    return resp


@patch("app.notifiers.requests.post")
def test_wechat_test_send_success_and_payload(mock_post):
    """Token is fetched once, then the template message carries title/content as {{x.DATA}} values."""
    from app import notifiers as mod

    mod._wechat_token_cache.clear()
    mock_post.side_effect = [
        _wx_resp({"access_token": "TOKEN1", "expires_in": 7200}),
        _wx_resp({"errcode": 0, "errmsg": "ok"}),
    ]

    send_wechat_test(
        {"app_id": "wxABC", "app_secret": "SEC", "template_id": "TPL", "openids": ["oUSER1"]},
        "标题", "正文\n第二行",
    )

    assert mock_post.call_count == 2
    token_call, send_call = mock_post.call_args_list
    assert token_call.args[0] == mod._WECHAT_TOKEN_URL
    assert token_call.kwargs["json"]["force_refresh"] is False
    assert send_call.args[0] == mod._WECHAT_SEND_URL
    assert send_call.kwargs["params"] == {"access_token": "TOKEN1"}
    assert send_call.kwargs["json"] == {
        "touser": "oUSER1",
        "template_id": "TPL",
        "data": {"title": {"value": "标题"}, "content": {"value": "正文\n第二行"}},
    }


@patch("app.notifiers.requests.post")
def test_wechat_test_error_surfaces_wechat_message(mock_post):
    """WeChat's errcode/errmsg (e.g. 40003 bad openid) must appear in the raised error."""
    from app import notifiers as mod

    mod._wechat_token_cache.clear()
    mock_post.side_effect = [
        _wx_resp({"access_token": "T", "expires_in": 7200}),
        _wx_resp({"errcode": 40003, "errmsg": "invalid openid"}),
    ]

    with pytest.raises(RuntimeError, match="40003 invalid openid"):
        send_wechat_test({"app_id": "wx", "app_secret": "s", "template_id": "t", "openids": ["o1"]}, "a", "b")


@patch("app.notifiers.requests.post")
def test_wechat_test_retries_once_on_stale_token(mock_post):
    """A 40001 stale token triggers one forced refresh, then the send is retried."""
    from app import notifiers as mod

    mod._wechat_token_cache.clear()
    mock_post.side_effect = [
        _wx_resp({"access_token": "OLD", "expires_in": 7200}),
        _wx_resp({"errcode": 40001, "errmsg": "invalid credential"}),
        _wx_resp({"access_token": "NEW", "expires_in": 7200}),
        _wx_resp({"errcode": 0, "errmsg": "ok"}),
    ]

    send_wechat_test({"app_id": "wx", "app_secret": "s", "template_id": "t", "openids": ["o1"]}, "a", "b")

    assert mock_post.call_count == 4
    force_flags = [c.kwargs["json"]["force_refresh"] for c in mock_post.call_args_list if c.args[0] == mod._WECHAT_TOKEN_URL]
    assert force_flags == [False, True]
    sent_tokens = [c.kwargs["params"]["access_token"] for c in mock_post.call_args_list if c.args[0] == mod._WECHAT_SEND_URL]
    assert sent_tokens == ["OLD", "NEW"]


def test_build_birthday_burst_messages_counts_down_to_the_finale():
    match = evaluate_event(_event(event_type="birthday", name="小明", year=1996, month=10, day=15, note="订蛋糕"), date(2026, 10, 15))[0]
    assert match.days_until == 0
    messages = build_birthday_burst_messages(match, 5)
    assert [title for title, _ in messages] == [
        "🥳 生日倒计时 5：小明", "🥳 生日倒计时 4：小明", "🥳 生日倒计时 3：小明",
        "🥳 生日倒计时 2：小明", "🎂 生日快乐：小明",
    ]
    assert "（第 1/5 条提醒）" in messages[0][1] and "30 岁" in messages[0][1]
    assert "2026-10-15" in messages[0][1]
    assert "现在就去送上祝福吧" in messages[4][1] and "订蛋糕" in messages[4][1]
    assert all("现在就去送上祝福吧" not in body for _, body in messages[:4])


def _burst_cfg() -> dict:
    return {
        "schedule": {"default_remind_days": [0]},
        "notifiers": {"bark": {"enabled": True}},
        "events": [
            {"id": "b_today", "name": "小明", "type": "birthday", "calendar": "solar", "date": "2026-10-15"},
            {"id": "a_today", "name": "领证纪念日", "type": "anniversary", "calendar": "solar", "date": "2026-10-15"},
            {"id": "b_later", "name": "小红", "type": "birthday", "calendar": "solar", "date": "1996-10-18"},
        ],
    }


@patch("main.dispatch_notifications", return_value=["bark"])
def test_midnight_burst_fires_five_messages_for_todays_birthdays_only(mock_dispatch, tmp_path: Path):
    today, store = date(2026, 10, 15), SentHistoryStore(tmp_path / "history.json")

    assert run_midnight_burst(_burst_cfg(), today, store) == 1
    assert mock_dispatch.call_count == 5  # 小明 only: the anniversary and 小红 (3 days out) stay quiet
    assert all("小明" in call.kwargs["title"] for call in mock_dispatch.call_args_list)
    assert all("倒计时" in call.kwargs["plain_body"] or "生日快乐" in call.kwargs["plain_body"] for call in mock_dispatch.call_args_list)

    # The burst lives under its own key: the morning push still delivers both day-0 reminders...
    assert store.has_sent("b_today:midnight-burst:2026-10-15")
    assert run_check(_burst_cfg(), today, store) == 2
    assert mock_dispatch.call_count == 6  # 5 burst + 1 daily digest (both day-0 matches share one digest)
    # ^ the digest is one dispatch for both matches (same channel set)

    # ...and the burst never repeats on the same day.
    assert run_midnight_burst(_burst_cfg(), today, store) == 0
    assert mock_dispatch.call_count == 6


@patch("main.dispatch_notifications", side_effect=NotificationError("bark: boom"))
def test_midnight_burst_not_marked_when_every_channel_fails(mock_dispatch, tmp_path: Path):
    today, store = date(2026, 10, 15), SentHistoryStore(tmp_path / "history.json")
    assert run_midnight_burst(_burst_cfg(), today, store) == 0
    assert mock_dispatch.call_count == 5  # it still tried all five messages
    assert not store.has_sent("b_today:midnight-burst:2026-10-15")


def test_progress_info_reports_age_and_elapsed_days():
    info = progress_info(_event(name="结婚纪念日", year=2022), date(2026, 12, 4))
    assert (info["next_date"], info["days_until"], info["years_next"]) == ("2027-05-20", 167, 5)
    assert info["elapsed_days"] == (date(2026, 12, 4) - date(2022, 5, 20)).days
    assert info["age_now"] is None  # ages belong to birthdays only

    info = progress_info(_event(event_type="birthday", name="小明", year=1996, month=10, day=15), date(2026, 12, 4))
    assert (info["age_now"], info["years_next"]) == (30, 31)  # 30 now, turning 31 next October
    info = progress_info(_event(event_type="birthday", name="小明", year=1996, month=10, day=15), date(2026, 10, 15))
    assert info["age_now"] == 30  # turns 30 on the day itself

    # Month-day-only events carry no birth year / origin, so those facts stay unknown
    info = progress_info(_event(name="纪念日", year=None), date(2026, 12, 4))
    assert info["elapsed_days"] is None and info["age_now"] is None and info["years_next"] is None
    assert info["days_until"] >= 0
