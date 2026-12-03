"""Unit tests for the WeChat test account callback server and its query menu."""

from __future__ import annotations

import hashlib
import urllib.error
import urllib.request
from unittest.mock import MagicMock, patch

import pytest

from app.wechat_callback import (
    CALLBACK_PATH,
    WeChatCallbackHub,
    build_text_reply,
    create_query_menu,
    message_command,
    parse_message_xml,
    verify_signature,
)

TOKEN = "TOKEN123"


def _signature(token: str, timestamp: str, nonce: str) -> str:
    return hashlib.sha1("".join(sorted((token, timestamp, nonce))).encode("utf-8")).hexdigest()


def _text_xml(content: str, *, from_user: str = "oUSER", to_user: str = "gh_test") -> bytes:
    return (
        f"<xml><ToUserName><![CDATA[{to_user}]]></ToUserName>"
        f"<FromUserName><![CDATA[{from_user}]]></FromUserName>"
        f"<CreateTime>1700000000</CreateTime><MsgType><![CDATA[text]]></MsgType>"
        f"<Content><![CDATA[{content}]]></Content></xml>"
    ).encode("utf-8")


def _click_xml(key: str) -> bytes:
    return (
        "<xml><ToUserName><![CDATA[gh_test]]></ToUserName><FromUserName><![CDATA[oUSER]]></FromUserName>"
        "<CreateTime>1700000000</CreateTime><MsgType><![CDATA[event]]></MsgType>"
        f"<Event><![CDATA[CLICK]]></Event><EventKey><![CDATA[{key}]]></EventKey></xml>"
    ).encode("utf-8")


@pytest.fixture()
def hub():
    hub = WeChatCallbackHub()
    hub.set_query_responder(lambda event_type: {"birthday": "🎂 生日清单内容", "countdown": "⏳ 倒计时清单内容"}.get(event_type))
    hub.ensure_started({"enabled": True, "token": TOKEN, "callback_host": "127.0.0.1", "callback_port": 0})
    yield hub
    hub.stop()


def _base(hub: WeChatCallbackHub) -> str:
    return f"http://127.0.0.1:{hub._server.server_address[1]}"  # the OS picked a free port


def _signed_query(**extra: str) -> str:
    timestamp, nonce = "1700000000", "n0nce"
    return f"signature={_signature(TOKEN, timestamp, nonce)}&timestamp={timestamp}&nonce={nonce}&" + "&".join(
        f"{key}={value}" for key, value in extra.items()
    )


def test_verify_signature_matches_wechat_scheme() -> None:
    assert verify_signature(TOKEN, _signature(TOKEN, "1", "abc"), "1", "abc")
    assert not verify_signature(TOKEN, _signature("other", "1", "abc"), "1", "abc")
    assert not verify_signature(TOKEN, "", "1", "abc")


def test_parse_message_and_build_reply_swap_to_and_from() -> None:
    fields = parse_message_xml(_text_xml("生日"))
    assert message_command(fields) == "birthday"
    reply = build_text_reply(fields["FromUserName"], fields["ToUserName"], "🎂 生日清单内容")
    assert "<ToUserName><![CDATA[oUSER]]></ToUserName>" in reply
    assert "<FromUserName><![CDATA[gh_test]]></FromUserName>" in reply
    assert "<MsgType><![CDATA[text]]></MsgType>" in reply
    assert "<Content><![CDATA[🎂 生日清单内容]]></Content>" in reply


def test_message_command_covers_click_subscribe_and_plain_text() -> None:
    assert message_command({"MsgType": "event", "Event": "CLICK", "EventKey": "countdown"}) == "countdown"
    assert message_command({"MsgType": "event", "Event": "subscribe"}) == "__help__"
    assert message_command({"MsgType": "text", "Content": "查询纪念日"}) == "anniversary"
    assert message_command({"MsgType": "text", "Content": "在吗"}) is None
    assert message_command({"MsgType": "event", "Event": "CLICK", "EventKey": "whatever"}) is None
    assert message_command({}) is None


def test_ensure_started_needs_enabled_and_token() -> None:
    hub = WeChatCallbackHub()
    hub.ensure_started({"enabled": True, "token": ""})
    assert hub.status["state"] == "stopped"
    hub.ensure_started({"enabled": False, "token": TOKEN})
    assert hub.status["state"] == "stopped"
    assert hub.status["running"] is False


def test_token_handshake_echoes_only_with_valid_signature(hub) -> None:
    url = f"{_base(hub)}{CALLBACK_PATH}?{_signed_query(echostr='ECHO123')}"
    with urllib.request.urlopen(url, timeout=5) as resp:
        assert (resp.status, resp.read().decode()) == (200, "ECHO123")

    timestamp, nonce = "1700000000", "n0nce"
    with pytest.raises(urllib.error.HTTPError, match="403"):
        urllib.request.urlopen(
            f"{_base(hub)}{CALLBACK_PATH}?signature=bad&timestamp={timestamp}&nonce={nonce}&echostr=x", timeout=5
        )


def test_text_message_is_answered_with_the_query_list(hub) -> None:
    req = urllib.request.Request(
        f"{_base(hub)}{CALLBACK_PATH}?{_signed_query()}",
        data=_text_xml("生日"),
        headers={"Content-Type": "text/xml"},
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        body = resp.read().decode("utf-8")
    assert "🎂 生日清单内容" in body and "<ToUserName><![CDATA[oUSER]]></ToUserName>" in body
    assert hub.status["last_event"].startswith("text：")


def test_click_menu_and_unrelated_text(hub) -> None:
    req = urllib.request.Request(
        f"{_base(hub)}{CALLBACK_PATH}?{_signed_query()}", data=_click_xml("countdown"), headers={"Content-Type": "text/xml"}
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        assert "⏳ 倒计时清单内容" in resp.read().decode("utf-8")

    req = urllib.request.Request(
        f"{_base(hub)}{CALLBACK_PATH}?{_signed_query()}", data=_text_xml("在吗"), headers={"Content-Type": "text/xml"}
    )
    with urllib.request.urlopen(req, timeout=5) as resp:
        assert (resp.status, resp.read().decode()) == (200, "success")  # acked, no visible reply


@patch("app.wechat_callback.requests.post")
@patch("app.wechat_callback._fetch_wechat_token", return_value="TOK")
def test_create_query_menu_payload_and_errors(mock_token, mock_post) -> None:
    resp = MagicMock()
    resp.ok = True
    resp.json.return_value = {"errcode": 0, "errmsg": "ok"}
    mock_post.return_value = resp

    assert create_query_menu({"app_id": "wx", "app_secret": "s"}) == {
        "ok": True, "buttons": ["查生日", "查纪念日", "查倒计时"]
    }
    assert mock_post.call_args.kwargs["params"] == {"access_token": "TOK"}
    assert mock_post.call_args.kwargs["json"]["button"][0] == {"type": "click", "name": "查生日", "key": "birthday"}

    resp.json.return_value = {"errcode": 40001, "errmsg": "invalid credential"}
    with pytest.raises(RuntimeError, match="invalid credential"):
        create_query_menu({"app_id": "wx", "app_secret": "s"})
    with pytest.raises(ValueError, match="appID"):
        create_query_menu({"app_id": "", "app_secret": ""})
