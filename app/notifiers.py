"""Push notification dispatchers for WxPusher, Email (SMTP), iOS Bark, QQ Bot (OneBot v11 WS), QQ official bot, and WeChat test account."""

from __future__ import annotations

import json
import logging
import queue
import smtplib
import threading
import time
import uuid
from datetime import datetime
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr
from http import HTTPStatus
from typing import Any, Optional
from urllib.parse import parse_qs, urlparse

import requests
from websockets.http11 import Response
from websockets.sync.client import connect as ws_connect
from websockets.sync.server import ServerConnection, serve as ws_serve

from app.qq_official import send_qq_official

logger = logging.getLogger(__name__)


class NotificationError(RuntimeError):
    """Raised when one or more enabled notification channels fail."""


def _validate_onebot_response(resp: dict[str, Any], action: str) -> None:
    status = resp.get("status")
    retcode = resp.get("retcode")
    if status == "ok" or retcode == 0:
        return
    raise RuntimeError(f"OneBot action '{action}' failed: {resp}")


def _build_onebot_actions(cfg: dict[str, Any], message: str) -> list[tuple[str, dict[str, Any]]]:
    def _coerce_id(raw: Any) -> int | str:
        s = str(raw).strip()
        return int(s) if s.isdigit() else s

    user_ids = [_coerce_id(u) for u in cfg.get("user_ids", []) if str(u).strip()]
    group_ids = [_coerce_id(g) for g in cfg.get("group_ids", []) if str(g).strip()]
    if not user_ids and not group_ids:
        raise ValueError("QQ Bot is enabled, but both 'user_ids' and 'group_ids' are empty.")

    actions: list[tuple[str, dict[str, Any]]] = []
    for uid in user_ids:
        actions.append(("send_private_msg", {"user_id": uid, "message": message}))
    for gid in group_ids:
        actions.append(("send_group_msg", {"group_id": gid, "message": message}))
    return actions


class ReverseOneBotHub:
    """Thread-safe OneBot v11 Reverse WebSocket server hub."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._connected_event = threading.Event()
        self._conn: Optional[ServerConnection] = None
        self._server: Any = None
        self._thread: Optional[threading.Thread] = None
        self._pending: dict[str, queue.Queue[dict[str, Any]]] = {}
        self._access_token: str = ""
        self._listen_key: Optional[tuple[str, int, str]] = None

    @property
    def is_running(self) -> bool:
        return self._server is not None and self._thread is not None and self._thread.is_alive()

    def ensure_started(self, host: str, port: int, access_token: str = "") -> None:
        key = (host, port, access_token)
        with self._lock:
            if self.is_running and self._listen_key == key:
                return
        if self.is_running:
            self.stop()

        self._access_token = access_token.strip()
        self._listen_key = key

        def _process_request(connection: ServerConnection, request: Any) -> Optional[Response]:
            if not self._access_token:
                return None
            auth = request.headers.get("Authorization", "")
            query = parse_qs(urlparse(request.path).query)
            token_param = query.get("access_token", [""])[0]
            if auth == f"Bearer {self._access_token}" or token_param == self._access_token:
                return None
            return connection.respond(HTTPStatus.UNAUTHORIZED, "Unauthorized\n")

        def _handler(websocket: ServerConnection) -> None:
            logger.info("OneBot Reverse WS client connected from %s", websocket.remote_address)
            with self._lock:
                self._conn = websocket
                self._connected_event.set()
            try:
                for raw in websocket:
                    if not isinstance(raw, str):
                        continue
                    try:
                        data = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    echo = data.get("echo")
                    if echo is not None:
                        with self._lock:
                            waiter = self._pending.get(str(echo))
                        if waiter is not None:
                            waiter.put(data)
            except Exception as exc:
                logger.info("OneBot Reverse WS client disconnected: %s", exc)
            finally:
                with self._lock:
                    if self._conn is websocket:
                        self._conn = None
                        self._connected_event.clear()

        server = ws_serve(
            _handler,
            host,
            port,
            process_request=_process_request,
        )
        self._server = server
        self._thread = threading.Thread(target=server.serve_forever, daemon=True, name="onebot-reverse-ws")
        self._thread.start()
        logger.info("OneBot Reverse WS server listening on %s:%s", host, port)

    def stop(self) -> None:
        with self._lock:
            server = self._server
            thread = self._thread
            self._server = None
            self._thread = None
            self._conn = None
            self._connected_event.clear()
        if server is not None:
            server.shutdown()
        if thread is not None:
            thread.join(timeout=5)

    def call_action(
        self,
        action: str,
        params: dict[str, Any],
        connect_timeout: float = 15.0,
        response_timeout: float = 10.0,
    ) -> dict[str, Any]:
        if not self._connected_event.wait(timeout=connect_timeout):
            raise TimeoutError("No QQ Bot connected to Reverse WebSocket within timeout.")

        echo = uuid.uuid4().hex
        waiter: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=1)
        with self._lock:
            conn = self._conn
            if conn is None:
                raise ConnectionError("QQ Bot Reverse WebSocket disconnected.")
            self._pending[echo] = waiter

        try:
            payload = json.dumps({"action": action, "params": params, "echo": echo}, ensure_ascii=False)
            conn.send(payload)
            return waiter.get(timeout=response_timeout)
        finally:
            with self._lock:
                self._pending.pop(echo, None)


reverse_onebot_hub = ReverseOneBotHub()


def send_wxpusher(cfg: dict[str, Any], title: str, summary: str, content: str) -> None:
    """Send notification via WxPusher API."""
    app_token = str(cfg.get("app_token", "")).strip()
    uids = [str(u).strip() for u in cfg.get("uids", []) if str(u).strip()]
    topic_ids = [int(t) for t in cfg.get("topic_ids", []) if str(t).strip()]

    if not app_token:
        raise ValueError("WxPusher is enabled, but 'app_token' is empty.")
    if not uids and not topic_ids:
        raise ValueError("WxPusher is enabled, but both 'uids' and 'topic_ids' are empty.")

    content_type = int(cfg.get("content_type", 1))
    payload: dict[str, Any] = {
        "appToken": app_token,
        "content": f"{title}\n\n{content}" if content_type == 1 else content,
        "summary": summary[:100],
        "contentType": content_type,
    }
    if uids:
        payload["uids"] = uids
    if topic_ids:
        payload["topicIds"] = topic_ids
    if cfg.get("url"):
        payload["url"] = str(cfg["url"])

    api_url = str(
        cfg.get("api_url", "https://wxpusher.zjiecode.com/api/send/message")
    ).strip()

    resp = requests.post(
        api_url,
        json=payload,
        timeout=15,
    )
    resp.raise_for_status()
    data = resp.json()
    if data.get("code") != 1000:
        raise RuntimeError(f"WxPusher API error: {data}")
    logger.info("WxPusher sent successfully.")


def send_email(cfg: dict[str, Any], title: str, plain_body: str, html_body: Optional[str] = None) -> None:
    """Send notification via SMTP email (supports SSL or STARTTLS)."""
    smtp_host = str(cfg.get("smtp_host", "")).strip()
    smtp_port = int(cfg.get("smtp_port", 465))
    use_ssl = bool(cfg.get("use_ssl", True))
    use_tls = bool(cfg.get("use_tls", False))
    username = str(cfg.get("username", "")).strip()
    password = str(cfg.get("password", "")).strip()
    sender = str(cfg.get("sender") or username).strip()
    sender_name = str(cfg.get("sender_name", "纪念日提醒助手")).strip()
    receivers = [str(r).strip() for r in cfg.get("receivers", []) if str(r).strip()]

    if not smtp_host or not username or not password or not receivers:
        raise ValueError("Email is enabled, but smtp_host/username/password/receivers is incomplete.")

    if html_body:
        msg: MIMEMultipart | MIMEText = MIMEMultipart("alternative")
        msg.attach(MIMEText(plain_body, "plain", "utf-8"))
        msg.attach(MIMEText(html_body, "html", "utf-8"))
    else:
        msg = MIMEText(plain_body, "plain", "utf-8")

    msg["Subject"] = Header(title, "utf-8")
    msg["From"] = formataddr((str(Header(sender_name, "utf-8")), sender))
    msg["To"] = ", ".join(receivers)

    if use_ssl:
        with smtplib.SMTP_SSL(smtp_host, smtp_port, timeout=20) as server:
            server.login(username, password)
            server.sendmail(sender, receivers, msg.as_string())
    else:
        with smtplib.SMTP(smtp_host, smtp_port, timeout=20) as server:
            if use_tls:
                server.starttls()
            server.login(username, password)
            server.sendmail(sender, receivers, msg.as_string())
    logger.info("Email sent successfully to %s.", receivers)


def send_bark(cfg: dict[str, Any], title: str, body: str) -> None:
    """Send notification via iOS Bark (supports single or multiple device keys)."""
    server_url = str(cfg.get("server_url", "https://api.day.app")).strip().rstrip("/")
    raw_keys = cfg.get("device_keys") or ([] if not cfg.get("device_key") else [cfg.get("device_key")])
    device_keys = [str(k).strip() for k in raw_keys if str(k).strip()]

    if not device_keys:
        raise ValueError("Bark is enabled, but 'device_keys' is empty.")

    for key in device_keys:
        payload: dict[str, Any] = {
            "device_key": key,
            "title": title,
            "body": body,
        }
        for opt in ("subtitle", "group", "sound", "icon", "url", "level"):
            if cfg.get(opt):
                payload[opt] = cfg[opt]

        resp = requests.post(
            f"{server_url}/push",
            json=payload,
            timeout=15,
        )
        try:
            data = resp.json()
        except ValueError:
            data = {}
        if not resp.ok or data.get("code") != 200:
            # Prefer the server's own message (e.g. "failed to get device token")
            # over the bare HTTP status that raise_for_status() would report.
            detail = str(data.get("message") or f"HTTP {resp.status_code}: {resp.text[:200]}")
            raise RuntimeError(f"Bark push failed for key '{key[:6]}...': {detail}")
    logger.info("Bark sent successfully to %d device(s).", len(device_keys))


# --- WeChat test account (微信公众平台测试号) template push, same API as go-wxpush ---

_WECHAT_TOKEN_URL = "https://api.weixin.qq.com/cgi-bin/stable_token"
_WECHAT_SEND_URL = "https://api.weixin.qq.com/cgi-bin/message/template/send"

# app_id -> (access_token, monotonic deadline); tokens live ~2h, refresh 5 min early.
_wechat_token_cache: dict[str, tuple[str, float]] = {}
_wechat_token_lock = threading.Lock()


def _fetch_wechat_token(app_id: str, app_secret: str, force_refresh: bool = False) -> str:
    """Get (and cache) an access_token for the WeChat test account."""
    with _wechat_token_lock:
        cached = _wechat_token_cache.get(app_id)
        if cached and not force_refresh and cached[1] > time.monotonic():
            return cached[0]

    resp = requests.post(
        _WECHAT_TOKEN_URL,
        json={"grant_type": "client_credential", "appid": app_id, "secret": app_secret,
              "force_refresh": force_refresh},
        timeout=15,
    )
    try:
        data = resp.json()
    except ValueError:
        raise RuntimeError(f"WeChat token request failed: HTTP {resp.status_code}: {resp.text[:200]}") from None
    token = data.get("access_token")
    if not token:
        raise RuntimeError(f"WeChat token error: {data.get('errcode')} {data.get('errmsg')}")
    try:
        expires_in = float(data.get("expires_in", 7200))
    except (TypeError, ValueError):
        expires_in = 7200.0
    with _wechat_token_lock:
        _wechat_token_cache[app_id] = (token, time.monotonic() + max(expires_in - 300, 300))
    return token


def send_wechat_test(cfg: dict[str, Any], title: str, body: str) -> None:
    """Send via a WeChat test account (测试号) template message.

    The account's template should contain the placeholders {{title.DATA}} and
    {{content.DATA}}; everything else in the template stays fixed.
    """
    app_id = str(cfg.get("app_id", "")).strip()
    app_secret = str(cfg.get("app_secret", "")).strip()
    template_id = str(cfg.get("template_id", "")).strip()
    openids = [str(o).strip() for o in (cfg.get("openids") or []) if str(o).strip()]
    if not (app_id and app_secret and template_id and openids):
        raise ValueError("微信测试号配置不完整：appID、appSecret、模板 ID、OpenID 都不能为空。")

    sent = 0
    errors: list[str] = []
    for openid in openids:
        payload: dict[str, Any] = {
            "touser": openid,
            "template_id": template_id,
            "data": {"title": {"value": title}, "content": {"value": body}},
        }
        data: dict[str, Any] = {}
        for force_refresh in (False, True):  # retry once on a stale token (40001/42001)
            token = _fetch_wechat_token(app_id, app_secret, force_refresh=force_refresh)
            resp = requests.post(_WECHAT_SEND_URL, params={"access_token": token}, json=payload, timeout=15)
            try:
                data = resp.json()
            except ValueError:
                data = {}
            if data.get("errcode") not in (40001, 42001) or force_refresh:
                break
        if data.get("errcode") == 0:
            sent += 1
            continue
        errors.append(f"'{openid[:8]}...': {data.get('errcode', resp.status_code)} {data.get('errmsg', resp.text[:120])}")

    if errors:
        raise RuntimeError(f"WeChat template send failed for {', '.join(errors)}")
    logger.info("WeChat test account push sent to %d user(s).", sent)


def send_qq_bot(cfg: dict[str, Any], title: str, body: str) -> None:
    """Send notification via QQ Bot OneBot v11 WebSocket (Forward or Reverse WS)."""
    message = f"{title}\n\n{body}"
    actions = _build_onebot_actions(cfg, message)
    mode = str(cfg.get("mode", "forward")).strip().lower()
    access_token = str(cfg.get("access_token", "")).strip()
    timeout = float(cfg.get("timeout", 15))

    if mode == "forward":
        ws_url = str(cfg.get("ws_url", "")).strip()
        if not ws_url:
            raise ValueError("QQ Bot forward mode requires 'ws_url'.")
        headers = {"Authorization": f"Bearer {access_token}"} if access_token else None
        with ws_connect(ws_url, additional_headers=headers, open_timeout=timeout) as ws:
            for action, params in actions:
                echo = uuid.uuid4().hex
                ws.send(json.dumps({"action": action, "params": params, "echo": echo}, ensure_ascii=False))
                while True:
                    raw = ws.recv(timeout=timeout)
                    if not isinstance(raw, str):
                        continue
                    resp = json.loads(raw)
                    if str(resp.get("echo", "")) == echo:
                        _validate_onebot_response(resp, action)
                        break
        logger.info("QQ Bot (forward WS) sent %d message(s).", len(actions))
        return

    if mode == "reverse":
        host = str(cfg.get("listen_host", "0.0.0.0")).strip()
        port = int(cfg.get("listen_port", 8088))
        connect_timeout = float(cfg.get("connect_timeout", timeout))
        reverse_onebot_hub.ensure_started(host, port, access_token)
        for action, params in actions:
            resp = reverse_onebot_hub.call_action(
                action,
                params,
                connect_timeout=connect_timeout,
                response_timeout=timeout,
            )
            _validate_onebot_response(resp, action)
        logger.info("QQ Bot (reverse WS) sent %d message(s).", len(actions))
        return

    raise ValueError(f"Unsupported qq_bot mode '{mode}'. Expected 'forward' or 'reverse'.")


def build_test_message(now: datetime) -> tuple[str, str, str, str]:
    """Build the (title, summary, plain_body, html_body) sent by --test-push and the web UI test button."""
    title = "🔔 纪念日提醒助手 - 测试推送"
    summary = "这是一条测试通知，说明你的推送配置已经生效！"
    plain_body = (
        f"🎉 恭喜！推送通道测试成功。\n"
        f"🕒 当前时间：{now.strftime('%Y-%m-%d %H:%M:%S %Z')}\n"
        f"📌 后续将在每天设定时间自动检查公历/农历纪念日并提前提醒。"
    )
    html_body = (
        f"<div><h3>{title}</h3>"
        f"<p>🎉 恭喜！推送通道测试成功。</p>"
        f"<p>🕒 当前时间：{now.strftime('%Y-%m-%d %H:%M:%S %Z')}</p>"
        f"<p>📌 后续将在每天设定时间自动检查公历/农历纪念日并提前提醒。</p></div>"
    )
    return title, summary, plain_body, html_body


def dispatch_notifications(
    notifiers_cfg: dict[str, Any],
    title: str,
    summary: str,
    plain_body: str,
    html_body: str,
    target_channels: Optional[list[str]] = None,
    failures: Optional[list[tuple[str, str]]] = None,
) -> list[str]:
    """Dispatch notifications to all enabled (and allowed) channels. Returns succeeded channel names.

    `failures`, when given, collects (channel, error) pairs so callers can report per-channel results.
    """
    channels = target_channels or ["wxpusher", "email", "bark", "qq_bot", "qq_official", "wechat_test"]
    succeeded: list[str] = []
    errors: list[str] = []

    for channel in channels:
        ch_cfg = notifiers_cfg.get(channel, {})
        if not ch_cfg or not ch_cfg.get("enabled", False):
            continue
        try:
            if channel == "wxpusher":
                content = html_body if int(ch_cfg.get("content_type", 1)) == 2 else plain_body
                send_wxpusher(ch_cfg, title, summary, content)
            elif channel == "email":
                send_email(ch_cfg, title, plain_body, html_body)
            elif channel == "bark":
                send_bark(ch_cfg, title, plain_body)
            elif channel == "qq_bot":
                send_qq_bot(ch_cfg, title, plain_body)
            elif channel == "qq_official":
                send_qq_official(ch_cfg, title, plain_body)
            elif channel == "wechat_test":
                send_wechat_test(ch_cfg, title, plain_body)
            else:
                logger.warning("Unknown notification channel '%s', skipping.", channel)
                continue
            succeeded.append(channel)
        except Exception as exc:
            logger.exception("Failed to send via %s: %s", channel, exc)
            errors.append(f"{channel}: {exc}")
            if failures is not None:
                failures.append((channel, str(exc)))

    if errors and not succeeded:
        raise NotificationError("; ".join(errors))
    if errors:
        logger.warning("Partial notification failure: %s", "; ".join(errors))
    return succeeded
