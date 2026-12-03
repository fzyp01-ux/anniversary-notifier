"""QQ official bot channel: token handling, message sending, and the gateway listener against a fake gateway."""

from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pytest
import yaml
from websockets.exceptions import ConnectionClosed
from websockets.sync.server import serve

import main
from app import qq_official
from app.notifiers import dispatch_notifications
from app.qq_official import (
    ALREADY_BOUND,
    BIND_FAILED,
    BIND_HINT,
    BIND_OK_GROUP,
    BIND_OK_USER,
    CODE_ALPHABET,
    CODE_LENGTH,
    GROUP_WELCOME,
    INTENT_GROUP_AND_C2C_EVENT,
    QQOfficialClient,
    QQOfficialError,
    QQOfficialHub,
    ContactStore,
    send_qq_official,
)
from app.web_ui import ConfigStore

BOT = {"enabled": True, "app_id": "10203040", "app_secret": "s3cr3t", "user_openids": ["U_1"], "group_openids": [], "auto_reply": True}
USER = "USER_ABCDEFGHIJKL"
GROUP = "GROUP_XYZABCDEFGHIJ"
C2C_EVENT = {
    "id": "EVT_C2C",
    "t": "C2C_MESSAGE_CREATE",
    "d": {"id": "MSG-1", "author": {"user_openid": USER, "username": "小明"}, "content": "hi"},
}
GROUP_EVENT = {"id": "EVT_GROUP", "t": "GROUP_ADD_ROBOT", "d": {"group_openid": GROUP, "op_member_openid": USER}}


def _wait_until(predicate, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return
        time.sleep(0.05)
    raise AssertionError("condition was not met in time")


class FakeAPI:
    """Stands in for api.bot.qq.com: the token endpoint, the gateway URL, and sending messages."""

    def __init__(self, gateway_url: str) -> None:
        self.gateway_url = gateway_url
        self.token_calls = 0
        self.token_error: dict | None = None
        self.sends: list[tuple[str, dict, str]] = []  # url, body, Authorization header
        self.failed: dict[str, int] = {}  # openid -> HTTP status for its message call
        self.unauthorized = 0  # how many message calls get HTTP 401 before succeeding

    def token(self, url: str, **kwargs) -> MagicMock:
        self.token_calls += 1
        response = MagicMock()
        response.status_code = 200
        response.json.return_value = self.token_error or {"access_token": f"tok-{self.token_calls}", "expires_in": 7200}
        return response

    def request(self, method: str, url: str, headers: dict | None = None, json: dict | None = None, **kwargs) -> MagicMock:
        response = MagicMock()
        response.status_code = 200
        if url.endswith("/gateway"):
            response.json.return_value = {"url": self.gateway_url}
        elif url.endswith("/messages"):
            openid = url.split("/")[-2]
            self.sends.append((url, json, (headers or {}).get("Authorization", "")))
            if self.unauthorized:
                self.unauthorized -= 1
                response.status_code = 401
                response.json.return_value = {"message": "鉴权失败", "code": 11201}
            elif openid in self.failed:
                response.status_code = self.failed[openid]
                response.json.return_value = {"code": 22009, "message": "msg limit exceed"}
            else:
                response.json.return_value = {"id": "ROBOT-1", "timestamp": "2026-12-03T12:00:00+08:00"}
        else:
            response.status_code = 404
        return response


@pytest.fixture()
def install_api(monkeypatch):
    def install(api: FakeAPI) -> FakeAPI:
        monkeypatch.setattr(qq_official.requests, "request", api.request)
        monkeypatch.setattr(qq_official.requests, "post", api.token)
        return api

    return install


class FakeGateway:
    """Minimal stand-in for the QQ gateway: Hello, READY, heartbeats, and a way to push events."""

    def __init__(self) -> None:
        self.identifies: list[dict] = []
        self.resumes: list[dict] = []
        self.heartbeats: list[dict] = []
        self.connections: list = []
        self.server = serve(self._handler, "127.0.0.1", 0)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"ws://127.0.0.1:{self.server.socket.getsockname()[1]}"

    def _handler(self, ws) -> None:
        self.connections.append(ws)
        ws.send(json.dumps({"op": 10, "d": {"heartbeat_interval": 300}}))
        try:
            for raw in ws:
                message = json.loads(raw)
                if message["op"] == 2:
                    self.identifies.append(message)
                    ws.send(json.dumps({"op": 0, "id": "EVT_READY", "t": "READY", "s": 1, "d": {"session_id": "SESSION-1"}}))
                elif message["op"] == 6:
                    self.resumes.append(message)
                    ws.send(json.dumps({"op": 0, "id": "EVT_RESUMED", "t": "RESUMED", "s": 2, "d": {}}))
                elif message["op"] == 1:
                    self.heartbeats.append(message)
        except ConnectionClosed:
            pass  # the hub dropped the connection on purpose in some tests

    def push(self, event: dict) -> None:
        self.connections[-1].send(json.dumps({"op": 0, "s": 10, **event}))

    def close(self, code: int = 1000) -> None:
        self.connections[-1].close(code)

    def stop(self) -> None:
        self.server.shutdown()  # also closes the connections and waits for their handlers
        self.thread.join(timeout=5)


@pytest.fixture()
def gateway():
    fake = FakeGateway()
    yield fake
    fake.stop()


@pytest.fixture()
def hub():
    hub = QQOfficialHub()
    yield hub
    hub.stop()


def test_bad_credentials_are_detected_despite_http_200(install_api) -> None:
    api = install_api(FakeAPI("ws://unused"))
    api.token_error = {"code": 100007, "message": "appid invalid"}
    with pytest.raises(QQOfficialError, match="100007 appid invalid"):
        QQOfficialClient(BOT).gateway_url()
    with pytest.raises(ValueError, match="AppID 或 AppSecret"):
        QQOfficialClient({"app_id": "1", "app_secret": ""})


def test_send_text_caches_token_and_uses_official_request_shape(gateway, install_api) -> None:
    api = install_api(FakeAPI(gateway.url))
    client = QQOfficialClient(BOT)
    for openid in ("U_1", "U_2"):
        assert client.send_text("user", openid, "标题\n\n正文") == "ROBOT-1"
    assert client.send_text("group", "G_1", "hi", event_id="EVT_1") == "ROBOT-1"
    assert client.gateway_url() == gateway.url

    assert api.token_calls == 1  # fetched once, then reused
    url, body, auth = api.sends[0]
    assert (url, body, auth) == ("https://api.bot.qq.com/v2/users/U_1/messages", {"content": "标题\n\n正文", "msg_type": 0}, "QQBot tok-1")
    assert api.sends[2][1] == {"content": "hi", "msg_type": 0, "event_id": "EVT_1"}  # passive replies carry the event


def test_request_refreshes_token_once_on_401(gateway, install_api) -> None:
    api = install_api(FakeAPI(gateway.url))
    client = QQOfficialClient(BOT)
    api.unauthorized = 1
    client.send_text("user", "U_1", "hi")
    assert api.token_calls == 2
    assert [auth for _, _, auth in api.sends] == ["QQBot tok-1", "QQBot tok-2"]

    api.unauthorized = 5
    with pytest.raises(QQOfficialError, match="401.*11201 鉴权失败"):
        client.send_text("user", "U_1", "hi")
    assert api.unauthorized == 3  # one retry only


def test_send_qq_official_partial_and_total_failure(gateway, install_api) -> None:
    api = install_api(FakeAPI(gateway.url))
    cfg = {"app_id": "1", "app_secret": "s", "user_openids": "U_1\nU_2", "group_openids": "G_1, G_1"}
    api.failed = {"U_2": 429}
    send_qq_official(cfg, "标题", "正文")  # one failing target is logged, the others still go out
    assert sorted(url.split("/")[-2] for url, _, _ in api.sends) == ["G_1", "U_1", "U_2"]

    api.failed = {"U_1": 429, "U_2": 429, "G_1": 404}
    with pytest.raises(QQOfficialError, match="msg limit exceed"):
        send_qq_official(cfg, "标题", "正文")

    with pytest.raises(ValueError, match="openid 都为空"):
        send_qq_official({"app_id": "1", "app_secret": "s"}, "标题", "正文")


def test_dispatch_notifications_sends_via_qq_official(gateway, install_api) -> None:
    api = install_api(FakeAPI(gateway.url))
    assert dispatch_notifications({"qq_official": BOT}, "t", "s", "b", "<p>b</p>") == ["qq_official"]
    assert api.sends[0][1] == {"content": "t\n\nb", "msg_type": 0}


def test_contact_store_persists_and_sorts(tmp_path: Path) -> None:
    path = tmp_path / "contacts.json"
    store = ContactStore(path)
    store.record("user", USER, "小明", "发来单聊消息")
    store.record("group", GROUP, source="机器人被加入群聊")
    store.record("user", "", "no openid")  # ignored
    reloaded = ContactStore(path)
    first_seen = next(c for c in reloaded.all() if c["openid"] == USER)["first_seen"]
    assert {c["openid"]: c.get("name") for c in reloaded.all()} == {USER: "小明", GROUP: None}
    assert next(c for c in reloaded.all() if c["openid"] == GROUP)["source"] == "机器人被加入群聊"

    reloaded.record("user", USER, "小明二号", "发来单聊消息")  # a known contact is updated in place
    updated = next(c for c in ContactStore(path).all() if c["openid"] == USER)
    assert (updated["name"], updated["first_seen"]) == ("小明二号", first_seen)
    assert len(ContactStore(path).all()) == 2

    path.write_text(json.dumps({"contacts": [
        {"kind": "user", "openid": "OLD", "last_seen": "2026-01-01 00:00:00"},
        {"kind": "group", "openid": "NEW", "last_seen": "2026-12-03 12:00:00"},
    ]}), encoding="utf-8")
    assert [c["openid"] for c in ContactStore(path).all()] == ["NEW", "OLD"]  # most recent first

    path.write_text("not json", encoding="utf-8")
    assert ContactStore(path).all() == []
    ContactStore(path).record("group", GROUP)  # a broken file is replaced rather than crashing
    assert [c["openid"] for c in ContactStore(path).all()] == [GROUP]


def test_hub_connects_records_contacts_and_replies(gateway, hub, install_api, tmp_path: Path) -> None:
    api = install_api(FakeAPI(gateway.url))
    contacts = tmp_path / "qq_official_contacts.json"
    hub.ensure_started(BOT, tmp_path)
    _wait_until(lambda: hub.status["state"] == "online")
    assert gateway.identifies == [{
        "op": 2,
        "d": {"token": "QQBot tok-1", "intents": INTENT_GROUP_AND_C2C_EVENT, "shard": [0, 1]},
    }]

    gateway.push(C2C_EVENT)
    _wait_until(lambda: contacts.exists())
    contact = ContactStore(contacts).all()[0]
    assert (contact["kind"], contact["openid"], contact["name"], contact["source"]) == ("user", USER, "小明", "发来单聊消息")
    url, body, _ = api.sends[-1]
    assert (url, body) == (f"https://api.bot.qq.com/v2/users/{USER}/messages", {"content": BIND_HINT, "msg_type": 0, "msg_id": "MSG-1"})

    gateway.push(GROUP_EVENT)
    _wait_until(lambda: len(ContactStore(contacts).all()) == 2)
    url, body, _ = api.sends[-1]
    assert (url, body) == (f"https://api.bot.qq.com/v2/groups/{GROUP}/messages", {"content": GROUP_WELCOME, "msg_type": 0, "event_id": "EVT_GROUP"})

    _wait_until(lambda: gateway.heartbeats)  # heartbeats echo the last dispatch sequence
    assert gateway.heartbeats[-1] == {"op": 1, "d": 10}
    assert hub.status["last_event"] == "被加入群聊：" + qq_official.mask_openid(GROUP)

    hub.ensure_started(BOT, tmp_path)  # same bot: keeps the one connection
    assert len(gateway.connections) == 1


def test_hub_can_silence_auto_reply(gateway, hub, install_api, tmp_path: Path) -> None:
    api = install_api(FakeAPI(gateway.url))
    hub.ensure_started({**BOT, "auto_reply": False}, tmp_path)
    _wait_until(lambda: hub.status["state"] == "online")
    gateway.push(C2C_EVENT)
    _wait_until(lambda: (tmp_path / "qq_official_contacts.json").exists())
    assert api.sends == []


def test_hub_resumes_session_after_a_drop(gateway, hub, install_api, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(qq_official, "RECONNECT_BACKOFF", 0.1)
    install_api(FakeAPI(gateway.url))
    hub.ensure_started(BOT, tmp_path)
    _wait_until(lambda: hub.status["state"] == "online")
    gateway.push(C2C_EVENT)
    _wait_until(lambda: gateway.heartbeats and gateway.heartbeats[-1]["d"] == 10)

    gateway.close(code=4000)  # not a session-reset code: come back with Resume
    _wait_until(lambda: len(gateway.resumes) == 1)
    assert gateway.resumes[0] == {"op": 6, "d": {"token": "QQBot tok-1", "session_id": "SESSION-1", "seq": 10}}

    gateway.close(code=4013)  # invalid intents: the session is gone, so Identify from scratch
    _wait_until(lambda: len(gateway.identifies) == 2)


def test_hub_reports_bad_credentials_and_keeps_retrying(gateway, hub, install_api, tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(qq_official, "RECONNECT_BACKOFF", 0.05)
    api = install_api(FakeAPI(gateway.url))
    api.token_error = {"code": 100007, "message": "appid invalid"}
    hub.ensure_started(BOT, tmp_path)
    _wait_until(lambda: hub.status["state"] == "error")
    assert "appid invalid" in hub.status["detail"]
    _wait_until(lambda: api.token_calls >= 2)
    assert hub.is_running

    hub.stop()
    status = hub.status
    assert (status["running"], status["state"], status["detail"], status["last_event"]) == (False, "stopped", "", "")


def test_hub_follows_the_enabled_flag(gateway, hub, install_api, tmp_path: Path) -> None:
    install_api(FakeAPI(gateway.url))
    hub.ensure_started({**BOT, "enabled": False}, tmp_path)
    hub.ensure_started({"enabled": True, "app_id": "1", "app_secret": ""}, tmp_path)
    assert not hub.is_running

    hub.ensure_started(BOT, tmp_path)
    _wait_until(lambda: hub.status["state"] == "online")
    hub.ensure_started({**BOT, "enabled": False}, tmp_path)
    assert not hub.is_running and hub.status["state"] == "stopped"


def _online_with_store(hub, gateway, install_api, tmp_path: Path, receivers: dict | None = None):
    """Bring the hub online against the fake gateway, wired to a real config the way the daemon does."""
    config_path = tmp_path / "config.yaml"
    config_path.write_text(yaml.safe_dump({
        "schedule": {"push_time": "08:30"},
        "notifiers": {"qq_official": {**BOT, **(receivers or {})}},
        "events": [{"id": "trip", "name": "旅行", "type": "countdown", "calendar": "solar", "date": "2030-01-01"}],
    }, allow_unicode=True, sort_keys=False), encoding="utf-8")
    api = install_api(FakeAPI(gateway.url))
    hub.set_binder(ConfigStore(config_path, tmp_path).add_qq_official_receiver)
    hub.ensure_started(BOT, tmp_path)
    _wait_until(lambda: hub.status["state"] == "online")
    return api, ConfigStore(config_path, tmp_path)


def _private(msg_id: str, content: str, openid: str = USER) -> dict:
    return {"id": f"EVT_{msg_id}", "t": "C2C_MESSAGE_CREATE", "d": {"id": msg_id, "author": {"user_openid": openid, "username": "小明"}, "content": content}}


def test_binding_code_is_short_lived_and_shown_until_used(gateway, hub, install_api, tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="还没连上"):
        hub.new_binding_code()
    _online_with_store(hub, gateway, install_api, tmp_path)

    issued = hub.new_binding_code()
    assert len(issued["code"]) == CODE_LENGTH and set(issued["code"]) <= set(CODE_ALPHABET)
    assert re.fullmatch(r"\d\d:\d\d", issued["expires_at"])
    assert hub.new_binding_code() == issued  # reloading the page keeps showing the same code
    replacement = hub.new_binding_code(force=True)["code"]
    assert replacement != issued["code"] and hub.binding_code()["code"] == replacement

    hub._code_expires_at = time.time() - 1
    assert hub.binding_code() is None


def test_sending_the_code_in_a_private_chat_binds_that_account(gateway, hub, install_api, tmp_path: Path) -> None:
    api, store = _online_with_store(hub, gateway, install_api, tmp_path)
    code = hub.new_binding_code()["code"]

    gateway.push(_private("MSG-9", f"绑定 {code[:3].lower()} {code[3:].lower()}"))  # typed by hand: case and spacing vary
    _wait_until(lambda: hub.binding_code() is None)
    section = store.get_settings()["notifiers"]["qq_official"]
    assert (section["user_openids"], section["group_openids"]) == (["U_1", USER], [])  # existing receivers stay
    assert store.list_events()[0]["id"] == "trip"  # and so does the rest of the config
    url, body, _ = api.sends[-1]
    assert (url, body) == (f"https://api.bot.qq.com/v2/users/{USER}/messages", {"content": BIND_OK_USER, "msg_type": 0, "msg_id": "MSG-9"})
    binding = hub.recent_bindings()[0]
    assert (binding["kind"], binding["openid"], binding["name"], binding["seq"]) == ("user", USER, "小明", 1)

    gateway.push(_private("MSG-10", code))  # the code is spent
    _wait_until(lambda: len(api.sends) == 2)
    assert api.sends[-1][1]["content"] == BIND_HINT
    assert store.get_settings()["notifiers"]["qq_official"]["user_openids"] == ["U_1", USER]


def test_mentioning_the_bot_with_the_code_binds_the_group(gateway, hub, install_api, tmp_path: Path) -> None:
    api, store = _online_with_store(hub, gateway, install_api, tmp_path)
    code = hub.new_binding_code()["code"]
    mention = {"id": "EVT_G", "t": "GROUP_AT_MESSAGE_CREATE", "d": {"id": "MSG-G", "group_openid": GROUP, "author": {"member_openid": USER}, "content": f" {code}"}}
    gateway.push(mention)
    _wait_until(lambda: store.get_settings()["notifiers"]["qq_official"]["group_openids"] == [GROUP])
    url, body, _ = api.sends[-1]
    assert (url, body) == (f"https://api.bot.qq.com/v2/groups/{GROUP}/messages", {"content": BIND_OK_GROUP, "msg_type": 0, "msg_id": "MSG-G"})
    assert hub.recent_bindings()[0]["kind"] == "group"

    gateway.push({**mention, "id": "EVT_G2", "d": {**mention["d"], "id": "MSG-G2", "content": "在吗"}})
    time.sleep(0.5)
    assert len(api.sends) == 1  # a mention without a code stays unanswered in the group


def test_wrong_or_expired_code_never_binds(gateway, hub, install_api, tmp_path: Path) -> None:
    api, store = _online_with_store(hub, gateway, install_api, tmp_path)
    gateway.push(_private("MSG-1", "随便说点什么"))
    _wait_until(lambda: len(api.sends) == 1)
    assert api.sends[-1][1] == {"content": BIND_HINT, "msg_type": 0, "msg_id": "MSG-1"}
    gateway.push(_private("MSG-2", "AAAAAA"))
    time.sleep(0.5)
    assert len(api.sends) == 1  # the hint isn't repeated to the same account within the interval

    code = hub.new_binding_code(force=True)["code"]
    gateway.push(_private("MSG-3", code[:-1] + ("A" if code[-1] != "A" else "B")))
    time.sleep(0.5)
    assert store.get_settings()["notifiers"]["qq_official"]["user_openids"] == ["U_1"]
    assert hub.binding_code()["code"] == code  # a wrong guess doesn't spend the code

    hub._code_expires_at = time.time() - 1
    gateway.push(_private("MSG-4", code))
    time.sleep(0.5)
    assert store.get_settings()["notifiers"]["qq_official"]["user_openids"] == ["U_1"]


def test_binding_needs_somewhere_to_save_and_skips_known_receivers(gateway, hub, install_api, tmp_path: Path) -> None:
    api = install_api(FakeAPI(gateway.url))
    hub.ensure_started(BOT, tmp_path)  # no management page: nothing can store a binding
    _wait_until(lambda: hub.status["state"] == "online")
    code = hub.new_binding_code()["code"]
    gateway.push(_private("MSG-1", code))
    _wait_until(lambda: len(api.sends) == 1)
    assert api.sends[-1][1]["content"] == BIND_FAILED
    assert hub.binding_code()["code"] == code
    hub.stop()

    api, store = _online_with_store(hub, gateway, install_api, tmp_path, receivers={"user_openids": [USER]})
    code = hub.new_binding_code(force=True)["code"]
    gateway.push(_private("MSG-2", code))
    _wait_until(lambda: api.sends and api.sends[-1][1]["content"] == ALREADY_BOUND)
    assert hub.binding_code()["code"] == code
    assert store.get_settings()["notifiers"]["qq_official"]["user_openids"] == [USER]


def test_apply_live_notifiers_starts_the_official_listener(monkeypatch, tmp_path: Path) -> None:
    reverse, official = MagicMock(), MagicMock()
    monkeypatch.setattr(main, "reverse_onebot_hub", reverse)
    monkeypatch.setattr(main, "qq_official_hub", official)
    main._apply_live_notifiers({"notifiers": {"qq_bot": {"enabled": True, "mode": "forward"}, "qq_official": BOT}}, tmp_path)
    reverse.ensure_started.assert_not_called()
    official.ensure_started.assert_called_once_with(BOT, tmp_path)
    main._apply_live_notifiers({"notifiers": {}}, tmp_path)
    official.ensure_started.assert_called_with({}, tmp_path)


def test_daemon_passes_data_dir_and_stops_listeners_on_exit(tmp_path: Path) -> None:
    cfg = {"web": {"enabled": True}, "schedule": {}, "notifiers": {}}
    with (
        patch("main.signal.signal"),
        patch("main._apply_live_notifiers") as apply_live,
        patch("main.load_config", side_effect=KeyboardInterrupt),  # stop at the first reload
        patch("main.start_web_server") as start_web,
        patch("main.reverse_onebot_hub") as reverse,
        patch("main.qq_official_hub") as official,
    ):
        with pytest.raises(KeyboardInterrupt):
            main.run_daemon(cfg, tmp_path / "config.yaml", MagicMock(), ZoneInfo("Asia/Shanghai"), tmp_path / "state")

    apply_live.assert_called_once_with(cfg, tmp_path / "state")
    assert start_web.call_args.kwargs["data_dir"] == tmp_path / "state"
    start_web.return_value.stop.assert_called_once()
    reverse.stop.assert_called_once()
    official.stop.assert_called_once()


def test_match_query_command_accepts_menu_and_hand_typed_variants() -> None:
    assert qq_official.match_query_command("生日") == "birthday"
    assert qq_official.match_query_command(" /纪念日 ") == "anniversary"
    assert qq_official.match_query_command("#倒计时") == "countdown"
    assert qq_official.match_query_command("查询 生日") == "birthday"
    assert qq_official.match_query_command("@提醒机器人 倒计时") == "countdown"  # group mention carries the name
    assert qq_official.match_query_command("生日快乐") is None  # exact match only
    assert qq_official.match_query_command("在吗") is None


def test_menu_command_answers_with_the_event_list(gateway, hub, install_api, tmp_path: Path) -> None:
    api, store = _online_with_store(hub, gateway, install_api, tmp_path)
    hub.set_query_responder(store.build_query_reply)

    gateway.push(_private("MSG-Q1", "倒计时"))
    _wait_until(lambda: len(api.sends) == 1)
    url, body, _ = api.sends[-1]
    assert url == f"https://api.bot.qq.com/v2/users/{USER}/messages"
    assert body["msg_id"] == "MSG-Q1"
    assert "倒计时清单" in body["content"] and "旅行" in body["content"] and "2030-01-01" in body["content"]

    # A command works from a group mention too; unknown types get the friendly empty answer.
    mention = {"id": "EVT_G", "t": "GROUP_AT_MESSAGE_CREATE", "d": {"id": "MSG-G", "group_openid": GROUP, "author": {"member_openid": USER}, "content": "生日"}}
    gateway.push(mention)
    _wait_until(lambda: len(api.sends) == 2)
    assert api.sends[-1][0] == f"https://api.bot.qq.com/v2/groups/{GROUP}/messages"
    assert "生日清单" in api.sends[-1][1]["content"] and "还没有这类事件" in api.sends[-1][1]["content"]

    # Non-command messages keep the old behaviour (binding hint), and the responder can be detached.
    gateway.push(_private("MSG-Q2", "在吗"))
    _wait_until(lambda: len(api.sends) == 3)
    assert api.sends[-1][1]["content"] == BIND_HINT
    hub.set_query_responder(None)
    gateway.push(_private("MSG-Q3", "生日"))
    time.sleep(0.5)
    assert len(api.sends) == 3
