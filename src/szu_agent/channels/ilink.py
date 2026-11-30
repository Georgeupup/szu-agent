"""微信 iLink Bot 协议客户端：把爱小荔接进个人微信（微信里的 ClawBot 聊天入口）。

协议来源：腾讯官方开源的 OpenClaw 微信通道插件 github.com/Tencent/openclaw-weixin（MIT），
docs/protocol_zh_CN.md 以及 src/api/api.ts、src/auth/login-qr.ts、src/monitor/monitor.ts
（2026-11-19 对照 npm 上的 @tencent-weixin/openclaw-weixin 2.4.10 阅读）。我们不装 OpenClaw，
只照着插件的请求格式直接讲这套 HTTP JSON 协议，好让消息进入我们自己的对话图（确认中断、按人隔离、额度都还在）。

流程：
  登录   POST ilink/bot/get_bot_qrcode → 微信扫码 → GET ilink/bot/get_qrcode_status 长轮询 → bot_token + 扫码人 ilink_user_id
  收消息 POST ilink/bot/getupdates 长轮询（游标 get_updates_buf 要存下来，重启后接着收）
  回消息 POST ilink/bot/sendmessage，必须带上收到的那条消息里的 context_token（只能“对方先发、我再回”）
  正在输入 POST ilink/bot/getconfig 拿 typing_ticket → POST ilink/bot/sendtyping

bot_token 是登录凭证：只存在本机 600 文件里，不打印、不进日志。
"""

from __future__ import annotations

import base64
import json
import logging
import os
import secrets
import time
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

import httpx


log = logging.getLogger(__name__)

BASE_URL = "https://ilinkai.weixin.qq.com"
# channel_version 的前三段必须是 openclaw-weixin 插件的版本（后台按它判断支持哪些能力），
# 宿主自己的版本放在 “/” 后面（协议文档“插件版本号”一节）。这里写我们照着实现的那个版本
PLUGIN_VERSION = "2.4.10"
CHANNEL_VERSION = f"{PLUGIN_VERSION}/szu-agent-0.1.0"
APP_ID = "bot"  # 插件 package.json 的 ilink_appid
BOT_AGENT = "szu-agent/0.1.0"  # 只用于对方后台的日志归因，不参与鉴权
BOT_TYPE = "3"

LONG_POLL_TIMEOUT = 35.0  # 插件默认值；服务端会在 longpolling_timeout_ms 里给建议值
API_TIMEOUT = 15.0
LIGHT_TIMEOUT = 10.0
STALE_TOKEN = -14  # getupdates 返回 -14：凭证失效（插件会暂停这个账号一小时）

MSG_USER, MSG_BOT = 1, 2
STATE_FINISH = 2
ITEM_TEXT, ITEM_IMAGE, ITEM_VOICE, ITEM_FILE, ITEM_VIDEO = 1, 2, 3, 4, 5


class IlinkError(Exception):
    def __init__(self, code: str, message: str, *, ret: Any = None) -> None:
        super().__init__(message)
        self.code, self.message, self.ret = code, message, ret


def client_version(version: str = PLUGIN_VERSION) -> int:
    """iLink-App-ClientVersion：0x00MMNNPP，如 2.4.10 -> 0x0002040A。"""
    parts = [int(p) for p in version.split(".")[:3]] + [0, 0, 0]
    return ((parts[0] & 0xFF) << 16) | ((parts[1] & 0xFF) << 8) | (parts[2] & 0xFF)


def random_uin() -> str:
    """X-WECHAT-UIN：随机 uint32 的十进制字符串再 base64（插件每个请求都换一个）。"""
    return base64.b64encode(str(int.from_bytes(secrets.token_bytes(4), "big")).encode()).decode()


# ------------------------------ 登录凭证 ------------------------------ #

@dataclass
class Account:
    bot_token: str
    bot_id: str
    owner_id: str  # 扫码绑定的那个微信用户（ilink_user_id）：只听他的
    base_url: str = BASE_URL
    created_at: float = 0.0
    web_url: str = ""  # 从哪个网址绑定的：微信里提示“去网页上登录”时给这个地址

    def __repr__(self) -> str:  # 防止 token 因为日志/异常打印而泄露
        return f"Account(bot_id={self.bot_id!r}, owner_id=***, bot_token=***)"

    __str__ = __repr__


def wechat_dir(user_id: str = "local") -> Path:
    from .. import users

    users.private_dir(users.user_dir(user_id))
    return users.private_dir(users.wechat_dir(user_id))


def write_private(path: Path, data: dict[str, Any]) -> None:
    """先写临时文件再替换：写到一半断电也不会留下半个 JSON；权限 600。"""
    tmp = path.with_suffix(".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False)
    os.replace(tmp, path)
    try:
        path.chmod(0o600)
    except OSError:
        pass


class AccountStore:
    """一个爱小荔用户绑定的微信 bot（每个用户各自扫码，各有一个 bot）。"""

    def __init__(self, user_id: str = "local", path: Path | None = None) -> None:
        self.path = path or wechat_dir(user_id) / "account.json"

    def load(self) -> Account | None:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return Account(**{k: data[k] for k in Account.__dataclass_fields__ if k in data})
        except (FileNotFoundError, json.JSONDecodeError, TypeError, KeyError):
            return None

    def save(self, account: Account) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_private(self.path, asdict(account))

    def delete(self) -> bool:
        try:
            self.path.unlink()
            return True
        except FileNotFoundError:
            return False


# ------------------------------ HTTP ------------------------------ #

class IlinkClient:
    def __init__(self, token: str | None = None, base_url: str = BASE_URL, *,
                 transport: httpx.AsyncBaseTransport | None = None) -> None:
        self.token = token
        self.base_url = base_url.rstrip("/")
        self.http = httpx.AsyncClient(transport=transport, timeout=API_TIMEOUT)

    async def aclose(self) -> None:
        await self.http.aclose()

    def _common_headers(self) -> dict[str, str]:
        return {"iLink-App-Id": APP_ID, "iLink-App-ClientVersion": str(client_version())}

    def _post_headers(self, auth: bool) -> dict[str, str]:
        h = {"Content-Type": "application/json", "AuthorizationType": "ilink_bot_token",
             "X-WECHAT-UIN": random_uin(), **self._common_headers()}
        if auth and self.token:
            h["Authorization"] = f"Bearer {self.token}"
        return h

    async def _post(self, endpoint: str, body: dict[str, Any], *, timeout: float = API_TIMEOUT,
                    auth: bool = True, base: str | None = None) -> dict[str, Any]:
        if auth:
            body = {**body, "base_info": {"channel_version": CHANNEL_VERSION, "bot_agent": BOT_AGENT}}
        resp = await self.http.post(f"{base or self.base_url}/{endpoint}", json=body,
                                    headers=self._post_headers(auth), timeout=timeout)
        resp.raise_for_status()
        return resp.json() if resp.content else {}

    # ---- 登录 ----

    async def get_bot_qrcode(self, local_tokens: list[str] | None = None) -> dict[str, Any]:
        """本人绑定：请求体只有 local_token_list，不带 Authorization 和 base_info（协议文档“获取绑定二维码”）。"""
        data = await self._post(f"ilink/bot/get_bot_qrcode?bot_type={BOT_TYPE}",
                                {"local_token_list": (local_tokens or [])[:10]}, auth=False, base=BASE_URL)
        if not data.get("qrcode") or not data.get("qrcode_img_content"):
            raise IlinkError("QR_FAILED", "没有拿到微信绑定二维码，稍后再试")
        return data

    async def qrcode_status(self, qrcode: str, verify_code: str | None = None, *,
                            base: str = BASE_URL, timeout: float = LONG_POLL_TIMEOUT) -> dict[str, Any]:
        """长轮询绑定状态。只带应用请求头；超时、网络错误都按 wait 处理（插件同样如此）。"""
        params = {"qrcode": qrcode, **({"verify_code": verify_code} if verify_code else {})}
        try:
            resp = await self.http.get(f"{base}/ilink/bot/get_qrcode_status", params=params,
                                       headers=self._common_headers(), timeout=timeout)
            resp.raise_for_status()
            return resp.json()
        except (httpx.HTTPError, json.JSONDecodeError):
            return {"status": "wait"}

    # ---- 消息 ----

    async def get_updates(self, buf: str, timeout: float = LONG_POLL_TIMEOUT) -> dict[str, Any]:
        """客户端超时 = 这段时间没有新消息，返回空结果（不是错误）。多给 5 秒，让服务端先按约定时间返回。"""
        try:
            return await self._post("ilink/bot/getupdates", {"get_updates_buf": buf}, timeout=timeout + 5)
        except httpx.TimeoutException:
            return {"ret": 0, "msgs": [], "get_updates_buf": buf}

    async def send_raw(self, to: str, text: str, context_token: str | None) -> dict[str, Any]:
        """发一条文字，原样返回响应（主动推送实验 channels/probe.py 要看 ret / errcode / errmsg）。"""
        msg = {"from_user_id": "", "to_user_id": to, "client_id": f"szu-agent-{secrets.token_hex(8)}",
               "message_type": MSG_BOT, "message_state": STATE_FINISH,
               "item_list": [{"type": ITEM_TEXT, "text_item": {"text": text}}]}
        if context_token:
            msg["context_token"] = context_token
        return await self._post("ilink/bot/sendmessage", {"msg": msg})

    async def send_text(self, to: str, text: str, context_token: str | None) -> None:
        data = await self.send_raw(to, text, context_token)
        if data.get("ret") not in (None, 0):
            raise IlinkError("SEND_FAILED", f"微信消息发送失败（ret={data.get('ret')}）", ret=data.get("ret"))

    async def typing_ticket(self, user_id: str, context_token: str | None) -> str | None:
        body = {"ilink_user_id": user_id, **({"context_token": context_token} if context_token else {})}
        data = await self._post("ilink/bot/getconfig", body, timeout=LIGHT_TIMEOUT)
        return data.get("typing_ticket") if data.get("ret") == 0 else None

    async def send_typing(self, user_id: str, ticket: str, typing: bool) -> None:
        await self._post("ilink/bot/sendtyping", {"ilink_user_id": user_id, "typing_ticket": ticket,
                                                  "status": 1 if typing else 2}, timeout=LIGHT_TIMEOUT)

    async def notify(self, start: bool) -> None:
        await self._post(f"ilink/bot/msg/{'notifystart' if start else 'notifystop'}", {}, timeout=LIGHT_TIMEOUT)


# ------------------------------ 扫码绑定 ------------------------------ #

MAX_QR_REFRESH = 3
LOGIN_DEADLINE = 8 * 60


async def login(client: IlinkClient, *, show_qr: Callable[[str], None], ask_pin: Callable[[], Awaitable[str]],
                on_scanned: Callable[[], None] = lambda: None, local_tokens: list[str] | None = None,
                clock: Callable[[], float] = time.monotonic) -> Account:
    """本人绑定（不走实名 CGI）：按协议文档“轮询绑定状态与 PIN”的状态图实现。

    show_qr 收到的是二维码内容（要画成二维码给手机微信扫）；手机上出现数字时 ask_pin 读入，
    放到**下一次**轮询的 verify_code 里（返回 need_verifycode 的那次请求本身不带）。
    """
    qr = await client.get_bot_qrcode(local_tokens)
    show_qr(qr["qrcode_img_content"])
    poll_base, pin, refreshes, scanned = BASE_URL, None, 1, False
    deadline = clock() + LOGIN_DEADLINE
    while clock() < deadline:
        st = await client.qrcode_status(qr["qrcode"], pin, base=poll_base)
        status = str(st.get("status") or "wait")
        if "need_verifycode" in status:
            pin = (await ask_pin()).strip() or None
            continue
        if status == "scaned":
            pin = None  # 数字已被接受，之后不再带
            if not scanned:
                scanned = True
                on_scanned()
        elif status == "scaned_but_redirect" and st.get("redirect_host"):
            poll_base = f"https://{st['redirect_host']}"
        elif status == "confirmed":
            if not st.get("bot_token") or not st.get("ilink_user_id"):
                raise IlinkError("LOGIN_FAILED", "微信确认了，但没有返回登录凭证")
            return Account(bot_token=st["bot_token"], bot_id=str(st.get("ilink_bot_id") or ""),
                           owner_id=st["ilink_user_id"], base_url=(st.get("baseurl") or BASE_URL).rstrip("/"),
                           created_at=time.time())
        elif status in ("expired", "verify_code_blocked"):
            refreshes += 1
            if refreshes > MAX_QR_REFRESH:
                raise IlinkError("LOGIN_EXPIRED", "二维码多次过期，请稍后重新运行 szu-agent wechat login")
            pin, scanned, poll_base = None, False, BASE_URL
            qr = await client.get_bot_qrcode(local_tokens)
            show_qr(qr["qrcode_img_content"])
        elif status == "binded_redirect":
            raise IlinkError("ALREADY_BOUND", "这个微信已经绑定过爱小荔，本机保存的凭证可以继续用；"
                                              "要换绑先运行 szu-agent wechat logout")
    raise IlinkError("LOGIN_EXPIRED", "等待扫码超时，请重新运行 szu-agent wechat login")
