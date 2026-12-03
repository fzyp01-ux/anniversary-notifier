"""QQ official bot channel (QQ 开放平台): access token, text messages, and the gateway event listener.

Docs: https://bot.q.qq.com/wiki/develop/api-v2/
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Optional

import requests
from websockets.exceptions import ConnectionClosed
from websockets.sync.client import connect as ws_connect

logger = logging.getLogger(__name__)

API_BASE = "https://api.bot.qq.com"
CONTACTS_FILE = "qq_official_contacts.json"
# C2C_MESSAGE_CREATE, GROUP_ADD_ROBOT, GROUP_AT_MESSAGE_CREATE and the other 单聊/群聊 events.
# The same events have to be allowed in the 开放平台 console, or the gateway refuses the connection.
INTENT_GROUP_AND_C2C_EVENT = 1 << 25
REQUEST_TIMEOUT = 15  # the docs recommend at least 5s for the message endpoint
HEARTBEAT_SECONDS = 30.0
RECONNECT_BACKOFF = 5.0  # doubled after every failed attempt, up to five minutes
# Close codes after which the session cannot be resumed.
_SESSION_RESET_CODES = {4004, 4010, 4011, 4012, 4013, 4014, 9001, 9005}

# A binding code is shown in the management page and sent to the bot by whoever should receive the
# reminders; the openid it arrives from becomes a receiver. One code at a time, one use, ten minutes.
CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTUVWXYZ"  # without 0/O and 1/I/L, which are easy to mistype
CODE_LENGTH = 6
CODE_TTL_SECONDS = 600.0
HINT_INTERVAL_SECONDS = 600.0  # the platform limits passive replies, so answer an unrelated message at most this often

BIND_OK_USER = "绑定成功，之后的提醒会发到这里。"
BIND_OK_GROUP = "绑定成功，之后的提醒会发到这个群。"
ALREADY_BOUND = "这里已经是提醒接收人了，不用再绑定。"
BIND_FAILED = "绑定没有成功，请到管理页查看原因。"
BIND_HINT = "这里是提醒机器人。把管理页上显示的绑定码发给我，就能把提醒绑定到这个账号。"
GROUP_WELCOME = "已加入群聊。在群里 @我 并发送管理页上的绑定码，就能把提醒绑定到这个群。"

# Menu/query commands: sending one of these to the bot (e.g. by tapping an open-platform custom
# menu whose 指令 is the keyword) makes it answer with every enabled event of that type.
QUERY_COMMANDS = {"生日": "birthday", "纪念日": "anniversary", "倒计时": "countdown", "天气": "weather"}


def match_query_command(content: str) -> Optional[str]:
    """Return the event type a message asks about, or None when it is not a query command.

    Tolerates spaces, a leading "/" or "#", and the "@机器人" mention group messages can carry.
    """
    text = content.strip()
    for prefix in ("/", "#", "查询", "查一下"):
        if text.startswith(prefix):
            text = text[len(prefix):]
    text = re.sub(r"\s+", "", text)
    if text in QUERY_COMMANDS:
        return QUERY_COMMANDS[text]
    if text.startswith("@"):
        for keyword, event_type in QUERY_COMMANDS.items():
            if text.endswith(keyword):
                return event_type
    return None

OP_DISPATCH, OP_HEARTBEAT, OP_IDENTIFY, OP_RESUME = 0, 1, 2, 6
OP_RECONNECT, OP_INVALID_SESSION, OP_HELLO = 7, 9, 10


class QQOfficialError(RuntimeError):
    """Raised when a call against the QQ open platform fails."""


class _Reconnect(Exception):
    """Raised inside a gateway session when the server asks for a reconnect (op 7)."""


def _text(cfg: dict[str, Any], key: str) -> str:
    return str(cfg.get(key) or "").strip()


def _json(resp: requests.Response) -> Any:
    try:
        return resp.json()
    except ValueError:
        return {}


def _describe(data: Any) -> str:
    if isinstance(data, dict):
        parts = [str(data[key]) for key in ("code", "message") if data.get(key) not in (None, "")]
        return " ".join(parts) or json.dumps(data, ensure_ascii=False)[:200]
    return str(data)[:200]


def split_lines(value: Any) -> list[str]:
    """Unique non-empty items from a list or a whitespace/comma separated string."""
    raw_values = value if isinstance(value, list) else re.split(r"[\s,，]+", str(value or ""))
    items: list[str] = []
    for raw in raw_values:
        text = str(raw).strip()
        if text and text not in items:
            items.append(text)
    return items


def mask_openid(openid: str) -> str:
    """Shorten an openid for logs; the full value is only shown in the management page."""
    return openid if len(openid) <= 10 else f"{openid[:6]}…{openid[-4:]}"


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _close_code(exc: ConnectionClosed) -> Optional[int]:
    close = exc.rcvd or exc.sent
    return close.code if close is not None else None


class AccessTokenManager:
    """Fetches and caches the AppAccessToken, which lives at most two hours."""

    def __init__(self, app_id: str, app_secret: str, api_base: str) -> None:
        self.app_id = app_id
        self.app_secret = app_secret
        self.api_base = api_base
        self._token = ""
        self._expires_at = 0.0
        self._lock = threading.Lock()

    def get(self) -> str:
        with self._lock:
            if self._token and time.time() < self._expires_at - 120:
                return self._token
            resp = requests.post(
                f"{self.api_base}/app/getAppAccessToken",
                json={"appId": self.app_id, "clientSecret": self.app_secret},
                timeout=REQUEST_TIMEOUT,
            )
            data = _json(resp)
            if not isinstance(data, dict) or not data.get("access_token"):
                # Bad credentials still get HTTP 200, e.g. {"code": 100007, "message": "appid invalid"}.
                raise QQOfficialError(f"获取 access_token 失败：{_describe(data)}")
            self._token = str(data["access_token"])
            self._expires_at = time.time() + float(data.get("expires_in") or 7200)
            return self._token

    def invalidate(self) -> None:
        with self._lock:
            self._token = ""


class QQOfficialClient:
    """HTTP calls against the open platform, authenticated with the bot's AppID/AppSecret."""

    def __init__(self, cfg: dict[str, Any]) -> None:
        self.app_id = _text(cfg, "app_id")
        self.app_secret = _text(cfg, "app_secret")
        self.api_base = (_text(cfg, "api_base") or API_BASE).rstrip("/")
        if not self.app_id or not self.app_secret:
            raise ValueError("QQ 官方机器人缺少 AppID 或 AppSecret。")
        self.tokens = AccessTokenManager(self.app_id, self.app_secret, self.api_base)

    def _request(self, method: str, path: str, **kwargs: Any) -> dict[str, Any]:
        for attempt in (1, 2):
            resp = requests.request(
                method,
                f"{self.api_base}{path}",
                headers={"Authorization": f"QQBot {self.tokens.get()}", "X-Union-Appid": self.app_id},
                timeout=REQUEST_TIMEOUT,
                **kwargs,
            )
            if resp.status_code != 401 or attempt == 2:
                break
            self.tokens.invalidate()  # the cached token was rejected: fetch a new one and retry once
        data = _json(resp)
        if resp.status_code >= 400 or (isinstance(data, dict) and data.get("code") not in (None, 0)):
            raise QQOfficialError(f"HTTP {resp.status_code}：{_describe(data)}")
        return data if isinstance(data, dict) else {}

    def send_text(self, target: str, openid: str, content: str, *, msg_id: str = "", event_id: str = "") -> str:
        """Post a text to a 单聊 openid (target "user") or a 群聊 openid (target "group").

        Without `msg_id`/`event_id` this is a 主动消息, which the platform limits more strictly.
        """
        body: dict[str, Any] = {"content": content, "msg_type": 0}
        if msg_id:
            body["msg_id"] = msg_id
        if event_id:
            body["event_id"] = event_id
        data = self._request("POST", f"/v2/{target}s/{openid}/messages", json=body)
        return str(data.get("id", ""))

    def gateway_url(self) -> str:
        return str(self._request("GET", "/gateway").get("url") or "")


def send_qq_official(cfg: dict[str, Any], title: str, body: str) -> None:
    """Send the text to every configured 单聊 openid and 群聊 openid."""
    client = QQOfficialClient(cfg)
    content = f"{title}\n\n{body}"
    targets = [("user", openid) for openid in split_lines(cfg.get("user_openids"))]
    targets += [("group", openid) for openid in split_lines(cfg.get("group_openids"))]
    if not targets:
        raise ValueError("QQ 官方机器人已启用，但单聊和群聊的 openid 都为空。")

    errors: list[str] = []
    for target, openid in targets:
        try:
            client.send_text(target, openid, content)
        except Exception as exc:
            logger.warning("QQ official bot: sending to %s %s failed: %s", target, mask_openid(openid), exc)
            errors.append(f"{mask_openid(openid)}：{exc}")
    if len(errors) == len(targets):
        raise QQOfficialError("；".join(errors))
    logger.info("QQ official bot sent %d/%d message(s).", len(targets) - len(errors), len(targets))


class ContactStore:
    """The openids seen in gateway events, kept in a JSON file under the data directory.

    The platform offers no way to look up who can receive messages, so this file is the only
    source of receiver openids.
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.Lock()
        self._contacts: dict[str, dict[str, Any]] = {}
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            loaded = {}
        for item in loaded.get("contacts", []) if isinstance(loaded, dict) else []:
            if isinstance(item, dict) and item.get("openid"):
                self._contacts[f"{item.get('kind')}:{item['openid']}"] = item

    def record(self, kind: str, openid: str, name: str = "", source: str = "") -> None:
        if not openid:
            return
        with self._lock:
            contact = self._contacts.get(f"{kind}:{openid}") or {
                "kind": kind,
                "openid": openid,
                "first_seen": _now(),
            }
            contact["last_seen"] = _now()
            contact["source"] = source
            if name:
                contact["name"] = name
            self._contacts[f"{kind}:{openid}"] = contact
            try:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self.path.write_text(
                    json.dumps({"contacts": self.all()}, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
            except OSError:
                logger.exception("Failed to save QQ official bot contacts to %s.", self.path)

    def all(self) -> list[dict[str, Any]]:
        return sorted(self._contacts.values(), key=lambda c: str(c.get("last_seen", "")), reverse=True)


class QQOfficialHub:
    """Keeps one gateway WebSocket open so openids can be discovered and the connection status reported.

    Sending only needs HTTP, but openids only ever appear in events, which is why the listener
    has to stay connected for as long as the daemon runs.
    """

    def __init__(self) -> None:
        self._lifecycle = threading.RLock()
        self._lock = threading.RLock()
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self._key: Optional[tuple[str, str, str, Path]] = None
        self._client: Optional[QQOfficialClient] = None
        self._contacts: Optional[ContactStore] = None
        self._auto_reply = True
        self._session_id = ""
        self._last_seq = 0
        self._state = "stopped"
        self._detail = ""
        self._since = ""
        self._last_event = ""
        self._last_event_at = ""
        self._binder: Optional[Callable[[str, str], bool]] = None
        self._query_responder: Optional[Callable[[str], Optional[str]]] = None
        self._code = ""
        self._code_expires_at = 0.0
        self._binding_seq = 0
        self._bindings: list[dict[str, Any]] = []  # latest first; lets the page report bindings as they happen
        self._hint_at: dict[str, float] = {}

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
            self._state, self._detail, self._since = state, detail, _now()

    def ensure_started(self, cfg: dict[str, Any], data_dir: Path) -> None:
        """Start the listener for this bot if it is not running yet; stop it when the channel is off."""
        cfg = cfg if isinstance(cfg, dict) else {}
        secret = _text(cfg, "app_secret")
        key = (
            _text(cfg, "app_id"),
            hashlib.sha256(secret.encode()).hexdigest()[:16],
            (_text(cfg, "api_base") or API_BASE).rstrip("/"),
            data_dir,
        )
        wanted = bool(cfg.get("enabled")) and bool(key[0]) and bool(secret)
        with self._lifecycle:
            self._auto_reply = bool(cfg.get("auto_reply", True))
            if self.is_running and self._key == key and wanted:
                return
            self.stop()
            if not wanted:
                return
            self._contacts = ContactStore(data_dir / CONTACTS_FILE)
            self._client = QQOfficialClient(cfg)
            self._key = key
            self._session_id, self._last_seq = "", 0
            self._stop.clear()
            self._set_state("connecting")
            self._thread = threading.Thread(target=self._run, daemon=True, name="qq-official-gateway")
            self._thread.start()
            logger.info("QQ official bot gateway listener started.")

    def stop(self) -> None:
        with self._lifecycle:
            self._stop.set()
            thread, self._thread = self._thread, None
            if thread is not None:
                thread.join(timeout=10)
            self._key = None
            self._client = None
            self._set_state("stopped")

    def _run(self) -> None:
        client = self._client
        backoff = RECONNECT_BACKOFF
        while not self._stop.is_set() and client is not None:
            try:
                self._session(client)
                backoff = RECONNECT_BACKOFF  # closed by the server without an error: reconnect shortly
                if self._stop.wait(2.0):
                    break
                self._set_state("connecting")
            except _Reconnect:
                backoff = RECONNECT_BACKOFF
                self._set_state("connecting")
            except Exception as exc:
                if self._stop.is_set():
                    break
                close_code = _close_code(exc) if isinstance(exc, ConnectionClosed) else None
                if close_code in _SESSION_RESET_CODES:
                    self._session_id, self._last_seq = "", 0
                    if close_code == 4004:
                        client.tokens.invalidate()  # invalid token: Identify again with a fresh one
                self._set_state("error", str(exc))
                logger.warning("QQ official bot gateway error, retrying in %.0fs: %s", backoff, exc)
                if self._stop.wait(backoff):
                    break
                backoff = min(backoff * 2, 300.0)
        if self._thread is threading.current_thread():
            self._set_state("stopped")

    def _session(self, client: QQOfficialClient) -> None:
        """Run one WebSocket connection until the server closes it or the hub is stopped."""
        url = client.gateway_url()
        if not url:
            raise QQOfficialError("网关没有返回地址。")
        identified = False
        heartbeat = HEARTBEAT_SECONDS
        last_heartbeat = time.monotonic()
        with ws_connect(url, open_timeout=REQUEST_TIMEOUT, close_timeout=5, ping_interval=None) as ws:
            self._set_state("identifying", url)
            while not self._stop.is_set():
                try:
                    raw = ws.recv(timeout=1.0)
                except TimeoutError:
                    raw = None
                if raw is not None:
                    message = json.loads(raw)
                    op = message.get("op")
                    data = message.get("d")
                    if op == OP_HELLO:
                        interval_ms = data.get("heartbeat_interval") if isinstance(data, dict) else None
                        if interval_ms:
                            heartbeat = max(1.0, float(interval_ms) / 1000.0)
                        self._authenticate(ws, client)
                        identified = True
                    elif op == OP_DISPATCH:
                        self._last_seq = int(message.get("s") or self._last_seq)
                        if message.get("t") in ("READY", "RESUMED"):
                            self._session_id = str((data or {}).get("session_id") or self._session_id)
                            self._set_state("online")
                            logger.info("QQ official bot gateway online.")
                        else:
                            # Replying goes over HTTP and may take seconds; keep receiving in the meantime.
                            threading.Thread(target=self._handle_event, args=(client, message), daemon=True).start()
                    elif op == OP_RECONNECT:
                        raise _Reconnect("网关要求重新连接。")
                    elif op == OP_INVALID_SESSION:
                        # `d` is True when the session may be resumed; otherwise it is gone.
                        if data is not True:
                            self._session_id, self._last_seq = "", 0
                        self._authenticate(ws, client)
                    elif op == OP_HEARTBEAT:
                        ws.send(json.dumps({"op": OP_HEARTBEAT, "d": self._last_seq or None}))
                if identified and time.monotonic() - last_heartbeat >= heartbeat:
                    ws.send(json.dumps({"op": OP_HEARTBEAT, "d": self._last_seq or None}))
                    last_heartbeat = time.monotonic()

    def _authenticate(self, ws: Any, client: QQOfficialClient) -> None:
        """Resume the previous session when there is one; otherwise Identify."""
        if self._session_id and self._last_seq:
            payload = {
                "op": OP_RESUME,
                "d": {"token": f"QQBot {client.tokens.get()}", "session_id": self._session_id, "seq": self._last_seq},
            }
        else:
            payload = {
                "op": OP_IDENTIFY,
                "d": {"token": f"QQBot {client.tokens.get()}", "intents": INTENT_GROUP_AND_C2C_EVENT, "shard": [0, 1]},
            }
        ws.send(json.dumps(payload))

    def _handle_event(self, client: QQOfficialClient, message: dict[str, Any]) -> None:
        event_type = str(message.get("t") or "")
        data = message.get("d") if isinstance(message.get("d"), dict) else {}
        event_id = str(message.get("id") or "")
        msg_id = str(data.get("id") or "")
        content = str(data.get("content") or "")
        contacts = self._contacts
        try:
            if event_type == "C2C_MESSAGE_CREATE":
                author = data.get("author") or {}
                openid = str(author.get("user_openid") or "")
                name = str(author.get("username") or "")
                if contacts:
                    contacts.record("user", openid, name, "发来单聊消息")
                self._note_event(f"单聊消息：{name or mask_openid(openid)}")
                if not openid or not msg_id:
                    return
                outcome = self._try_bind("user", openid, name, content)
                if outcome == "bound":
                    client.send_text("user", openid, BIND_OK_USER, msg_id=msg_id)
                elif outcome == "already":
                    client.send_text("user", openid, ALREADY_BOUND, msg_id=msg_id)
                elif outcome in ("unavailable", "failed"):
                    client.send_text("user", openid, BIND_FAILED, msg_id=msg_id)
                elif outcome == "nomatch" and (reply := self._query_reply(content)):
                    client.send_text("user", openid, reply, msg_id=msg_id)
                elif self._auto_reply and self._hint_allowed(openid):
                    client.send_text("user", openid, BIND_HINT, msg_id=msg_id)
            elif event_type == "GROUP_AT_MESSAGE_CREATE":
                openid = str(data.get("group_openid") or "")
                if contacts:
                    contacts.record("group", openid, "", "群内 @机器人")
                self._note_event(f"群聊消息：{mask_openid(openid)}")
                if not openid or not msg_id:
                    return
                outcome = self._try_bind("group", openid, "", content)
                if outcome == "bound":
                    client.send_text("group", openid, BIND_OK_GROUP, msg_id=msg_id)
                elif outcome == "already":
                    client.send_text("group", openid, ALREADY_BOUND, msg_id=msg_id)
                elif outcome in ("unavailable", "failed"):
                    client.send_text("group", openid, BIND_FAILED, msg_id=msg_id)
                elif outcome == "nomatch" and (reply := self._query_reply(content)):
                    client.send_text("group", openid, reply, msg_id=msg_id)
            elif event_type == "GROUP_ADD_ROBOT":
                openid = str(data.get("group_openid") or "")
                if contacts:
                    contacts.record("group", openid, "", "机器人被加入群聊")
                self._note_event(f"被加入群聊：{mask_openid(openid)}")
                if self._auto_reply and openid and event_id:
                    client.send_text("group", openid, GROUP_WELCOME, event_id=event_id)
            elif event_type == "GROUP_MSG_RECEIVE":
                openid = str(data.get("group_openid") or "")
                if contacts:
                    contacts.record("group", openid, "", "群主已允许机器人主动发言")
                self._note_event(f"群聊消息：{mask_openid(openid)}")
            elif event_type == "FRIEND_ADD":
                if contacts:
                    contacts.record("user", str(data.get("openid") or data.get("user_openid") or ""), "", "添加了机器人")
                self._note_event("新增好友")
        except Exception as exc:
            logger.warning("QQ official bot: failed to handle %s event: %s", event_type, exc)

    def _note_event(self, text: str) -> None:
        with self._lock:
            self._last_event, self._last_event_at = text, _now()

    def set_binder(self, binder: Optional[Callable[[str, str], bool]]) -> None:
        """Hand over the callable that stores a newly bound openid; see ConfigStore.add_qq_official_receiver."""
        self._binder = binder

    def set_query_responder(self, responder: Optional[Callable[[str], Optional[str]]]) -> None:
        """Hand over the callable that answers menu/query commands; see ConfigStore.build_query_reply."""
        self._query_responder = responder

    def _query_reply(self, content: str) -> Optional[str]:
        """The text for a query command, or None when the message is not one or nobody answers it."""
        event_type = match_query_command(content)
        if event_type is None:
            return None
        responder = self._query_responder
        if responder is None:
            return None
        try:
            return responder(event_type)
        except Exception:
            logger.exception("QQ official bot: failed to build the reply for command '%s'.", event_type)
            return None

    def binding_code(self) -> Optional[dict[str, str]]:
        """The code waiting to be sent to the bot, or None when there is none."""
        with self._lock:
            if self._code and time.time() < self._code_expires_at:
                return {"code": self._code, "expires_at": datetime.fromtimestamp(self._code_expires_at).strftime("%H:%M")}
            return None

    def new_binding_code(self, force: bool = False) -> dict[str, str]:
        """Show an unused code. The same one is handed out until it expires or is used, unless `force`."""
        with self._lock:
            if self._state != "online":
                raise ValueError("机器人还没连上，请先启用并保存，等连接状态变为“已连接”再生成绑定码。")
            current = self.binding_code()
            if current and not force:
                return current
            self._code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
            self._code_expires_at = time.time() + CODE_TTL_SECONDS
            logger.info("QQ official bot: new binding code generated.")
            return self.binding_code()  # type: ignore[return-value]

    def recent_bindings(self) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(item) for item in self._bindings]

    def _try_bind(self, kind: str, openid: str, name: str, content: str) -> str:
        """Match the message text against the active code and store the openid when it fits."""
        with self._lock:
            current = self.binding_code()
        code = current["code"] if current else ""
        # Case, spaces and punctuation don't matter: "绑定 7kqm 2x" binds just like "7KQM2X".
        if not code or code not in re.sub(r"[^A-Z0-9]", "", content.upper()):
            return "nomatch"
        binder = self._binder
        if binder is None:
            logger.warning("QQ official bot: a binding code arrived, but nothing is able to save it.")
            return "unavailable"
        try:
            bound = binder(kind, openid)
        except Exception:
            logger.exception("QQ official bot: failed to save the bound openid.")
            return "failed"
        if not bound:
            return "already"
        with self._lock:
            self._code = ""  # one code, one use
            self._binding_seq += 1
            self._bindings.insert(0, {"seq": self._binding_seq, "kind": kind, "openid": openid, "name": name, "time": _now()})
            del self._bindings[5:]
        logger.info("QQ official bot: %s %s bound with a code.", kind, mask_openid(openid))
        return "bound"

    def _hint_allowed(self, openid: str) -> bool:
        now = time.time()
        with self._lock:
            if now - self._hint_at.get(openid, 0.0) < HINT_INTERVAL_SECONDS:
                return False
            if len(self._hint_at) > 1000:
                self._hint_at.clear()
            self._hint_at[openid] = now
        return True


qq_official_hub = QQOfficialHub()
