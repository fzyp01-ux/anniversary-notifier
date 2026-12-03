"""Inbound webhook for the WeChat test account (微信公众平台测试号).

The sandbox's 接口配置信息 URL receives signed XML for every user message and menu click;
this module answers the Token handshake and replies to query commands with the event lists,
so the test account behaves like the QQ bot: send "生日" or tap a menu and get the list.
"""

from __future__ import annotations

import hashlib
import logging
import threading
import time
import xml.etree.ElementTree as ET
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable, Optional
from urllib.parse import parse_qs, urlparse

import requests

from app.notifiers import _fetch_wechat_token
from app.qq_official import match_query_command

logger = logging.getLogger(__name__)

CALLBACK_PATH = "/wechat/callback"
MENU_CREATE_URL = "https://api.weixin.qq.com/cgi-bin/menu/create"
DEFAULT_CALLBACK_HOST = "0.0.0.0"
DEFAULT_CALLBACK_PORT = 8766

# Menu buttons created by create_query_menu(); the keys are the event types build_query_reply knows.
QUERY_MENU_BUTTONS = (
    ("查生日", "birthday"),
    ("查纪念日", "anniversary"),
    ("查倒计时", "countdown"),
)

HELP_TEXT = "这里是纪念日提醒助手。回复“生日”“纪念日”或“倒计时”查看对应清单，也可以点下面的菜单。"


def verify_signature(token: str, signature: str, timestamp: str, nonce: str) -> bool:
    """WeChat's handshake/message signature: sha1 of the sorted token+timestamp+nonce."""
    parts = sorted((token, timestamp or "", nonce or ""))
    digest = hashlib.sha1("".join(parts).encode("utf-8")).hexdigest()
    return digest == (signature or "").lower()


def parse_message_xml(body: bytes) -> dict[str, str]:
    """Flatten one inbound message/event XML into a {tag: text} dict."""
    try:
        root = ET.fromstring(body)
    except ET.ParseError:
        return {}
    return {child.tag: (child.text or "") for child in root}


def build_text_reply(from_user: str, to_user: str, content: str) -> str:
    """The passive text answer; to/from are swapped relative to the incoming message."""
    return (
        "<xml>"
        f"<ToUserName><![CDATA[{from_user}]]></ToUserName>"
        f"<FromUserName><![CDATA[{to_user}]]></FromUserName>"
        f"<CreateTime>{int(time.time())}</CreateTime>"
        "<MsgType><![CDATA[text]]></MsgType>"
        f"<Content><![CDATA[{content}]]></Content>"
        "</xml>"
    )


def message_command(fields: dict[str, str]) -> Optional[str]:
    """The event type a message/event asks about, or None. Text reuses the QQ keyword matcher."""
    msg_type = fields.get("MsgType", "")
    if msg_type == "text":
        return match_query_command(fields.get("Content", ""))
    if msg_type == "event":
        if fields.get("Event") == "subscribe":
            return "__help__"
        if fields.get("Event", "").lower() == "click":
            event_key = fields.get("EventKey", "")
            return event_key if event_key in ("birthday", "anniversary", "countdown") else None
    return None


class WeChatCallbackHub:
    """Owns the small public HTTP server that answers WeChat's callbacks, qq_official-hub style."""

    def __init__(self) -> None:
        self._lifecycle = threading.RLock()
        self._lock = threading.RLock()
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._server: Optional[ThreadingHTTPServer] = None
        self._key: Optional[tuple[str, str, int]] = None
        self._token = ""
        self._responder: Optional[Callable[[str], Optional[str]]] = None
        self._state = "stopped"
        self._detail = ""
        self._since = ""
        self._last_event = ""
        self._last_event_at = ""

    @property
    def is_running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive()

    @property
    def status(self) -> dict[str, Any]:
        with self._lock:
            return {
                "running": self.is_running,
                "state": self._state,
                "detail": self._detail,
                "since": self._since,
                "last_event": self._last_event,
                "last_event_at": self._last_event_at,
            }

    def _set_state(self, state: str, detail: str = "") -> None:
        with self._lock:
            self._state, self._detail = state, detail
            self._since = time.strftime("%Y-%m-%d %H:%M:%S")

    def set_query_responder(self, responder: Optional[Callable[[str], Optional[str]]]) -> None:
        """Hand over the callable that answers queries; see ConfigStore.build_query_reply."""
        with self._lock:
            self._responder = responder

    def ensure_started(self, cfg: dict[str, Any]) -> None:
        """Start listening when the channel is enabled and a Token is set; stop otherwise."""
        token = str(cfg.get("token", "") or "").strip()
        host = str(cfg.get("callback_host", DEFAULT_CALLBACK_HOST) or DEFAULT_CALLBACK_HOST).strip()
        try:
            port = int(cfg.get("callback_port", DEFAULT_CALLBACK_PORT))
        except (TypeError, ValueError):
            port = DEFAULT_CALLBACK_PORT
        enabled = bool(cfg.get("enabled", False))

        if not enabled or not token:
            self.stop()
            return
        key = (token, host, port)
        with self._lifecycle:
            if self.is_running and self._key == key:
                return
            self.stop()
            self._token = token
            self._key = key
            self._stop = threading.Event()
            handler = _make_handler(self)
            try:
                server = ThreadingHTTPServer((host, port), handler)
            except OSError as exc:
                self._key = None
                self._set_state("error", f"回调端口 {host}:{port} 监听失败：{exc}")
                logger.error("WeChat callback server failed to listen on %s:%s: %s", host, port, exc)
                return
            self._server = server
            self._thread = threading.Thread(target=self._serve, args=(server,), daemon=True, name="wechat-callback")
            self._thread.start()
            self._set_state("listening", f"{host}:{port}")
            logger.info("WeChat callback server listening at http://%s:%s%s", host, port, CALLBACK_PATH)

    def _serve(self, server: ThreadingHTTPServer) -> None:
        try:
            server.serve_forever(poll_interval=0.5)
        finally:
            server.server_close()

    def stop(self) -> None:
        with self._lifecycle:
            server, thread = self._server, self._thread
            self._server, self._thread, self._key = None, None, None
            if server is not None:
                server.shutdown()
            if thread is not None:
                thread.join(timeout=5)
            if self._state not in ("stopped",):
                self._set_state("stopped")
                logger.info("WeChat callback server stopped.")

    # --- what the HTTP handler asks, kept here so tests can call them directly -----------------

    def token(self) -> str:
        with self._lock:
            return self._token

    def note_event(self, text: str) -> None:
        with self._lock:
            self._last_event, self._last_event_at = text, time.strftime("%Y-%m-%d %H:%M:%S")

    def reply_to(self, fields: dict[str, str]) -> Optional[str]:
        """The text to answer this message with; None means "ack without a visible reply"."""
        command = message_command(fields)
        if command is None:
            return None
        if command == "__help__":
            return HELP_TEXT
        responder = self._responder
        if responder is None:
            return HELP_TEXT
        try:
            return responder(command) or HELP_TEXT
        except Exception:
            logger.exception("WeChat callback: failed to build the reply for '%s'.", command)
            return None


def _make_handler(owner: WeChatCallbackHub) -> type[BaseHTTPRequestHandler]:
    class _CallbackHandler(BaseHTTPRequestHandler):
        # One shared hub per server; created fresh on every restart with the current Token.
        hub = owner

        def log_message(self, fmt: str, *args: Any) -> None:  # keep WeChat's polls out of the logs
            logger.debug("WeChat callback %s - %s", self.address_string(), fmt % args)

        def _verify(self, query: dict[str, list[str]]) -> bool:
            signature = (query.get("signature") or [""])[0]
            timestamp = (query.get("timestamp") or [""])[0]
            nonce = (query.get("nonce") or [""])[0]
            return verify_signature(self.hub.token(), signature, timestamp, nonce)

        def _send_text(self, body: str, status: HTTPStatus = HTTPStatus.OK) -> None:
            data = body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/plain; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def do_GET(self) -> None:  # noqa: N802 - the 接口配置信息 Token handshake
            query = parse_qs(urlparse(self.path).query)
            if urlparse(self.path).path != CALLBACK_PATH or not self._verify(query):
                self._send_text("forbidden", HTTPStatus.FORBIDDEN)
                return
            self._send_text((query.get("echostr") or [""])[0])

        def do_POST(self) -> None:  # noqa: N802 - user messages and menu clicks
            query = parse_qs(urlparse(self.path).query)
            if urlparse(self.path).path != CALLBACK_PATH or not self._verify(query):
                self._drain()
                self._send_text("forbidden", HTTPStatus.FORBIDDEN)
                return
            try:
                length = int(self.headers.get("Content-Length", "0") or 0)
                fields = parse_message_xml(self.rfile.read(length))
            except ValueError:
                fields = {}
            self.hub.note_event(f"{fields.get('MsgType', '?')}：{fields.get('Content') or fields.get('Event') or ''}")
            reply = self.hub.reply_to(fields)
            if reply is None:
                self._send_text("success")  # ack within the 5s window without replying in chat
                return
            self.send_response(HTTPStatus.OK)
            body = build_text_reply(fields.get("FromUserName", ""), fields.get("ToUserName", ""), reply).encode("utf-8")
            self.send_header("Content-Type", "application/xml; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def _drain(self) -> None:
            try:
                length = int(self.headers.get("Content-Length", "0") or 0)
            except ValueError:
                return
            if 0 < length <= 1 << 20:
                self.rfile.read(length)

    return _CallbackHandler


def create_query_menu(cfg: dict[str, Any]) -> dict[str, Any]:
    """Create the three query buttons on the test account (custom menu API)."""
    app_id = str(cfg.get("app_id", "")).strip()
    app_secret = str(cfg.get("app_secret", "")).strip()
    if not (app_id and app_secret):
        raise ValueError("生成菜单需要先填写微信测试号的 appID 和 appSecret。")
    token = _fetch_wechat_token(app_id, app_secret)
    payload = {"button": [{"type": "click", "name": name, "key": key} for name, key in QUERY_MENU_BUTTONS]}
    resp = requests.post(MENU_CREATE_URL, params={"access_token": token}, json=payload, timeout=15)
    try:
        data = resp.json()
    except ValueError:
        data = {}
    if data.get("errcode") not in (0, None) or not resp.ok:
        detail = data.get("errmsg") or f"HTTP {resp.status_code}: {resp.text[:200]}"
        raise RuntimeError(f"微信返回错误：{data.get('errcode', resp.status_code)} {detail}")
    return {"ok": True, "buttons": [name for name, _ in QUERY_MENU_BUTTONS]}


wechat_callback_hub = WeChatCallbackHub()
