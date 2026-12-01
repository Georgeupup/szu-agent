"""微信通道：iLink 收到的消息交给对话图，图的事件转成纯文本发回微信。

和网页共用同一个对话图、同一个 TurnRunner、同一份历史（微信里的对话在网页“历史会话”里也能看到、接着聊）。
网页上靠卡片完成的事，在微信里这样处理：

  确认卡片   图在 human_review 中断时，按**服务端锁定的预览**（不是模型的转述）生成确认消息，用户回复「确认」/「取消」。
             只有这个对话真的有待确认操作时，「确认」才会被当成确认；带选择的（取书地点、公共空间时段）
             解析成和卡片一样的 {pickup}/{slots}，由图写进工具参数，MCP 工具里还会再校验一次。
  登录/二次验证/手机号  不能在微信里做（密码、验证码不能经过聊天通道），只回网页地址。
  通知面板、充值卡片   把界面工具的参数转成文字；充值给校园卡服务大厅的链接（微信里直接能点开）。
  付款卡片   付款要在学校页面完成，提示去网页上的付款卡片。

身份：绑定从**已登录的网页**发起（网页上点“在微信里使用”→ 扫码），所以扫出来的 bot 属于发起绑定的那个爱小荔用户，
身份来自服务器端会话，不来自微信消息。每个用户各有一个 bot（各自的凭证、游标、对话），bot 只听扫码的那个微信（account.owner_id）。
微信和网页是同一个账号：学校登录状态、历史、记忆、额度都共用。单人模式下 user_id 就是 local（也可以用 szu-agent wechat login 绑定）。
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import secrets
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from langchain_core.messages import HumanMessage
from langgraph.types import Command

from urllib.parse import urlparse

from .. import users
from . import ilink
from .ilink import (ITEM_FILE, ITEM_IMAGE, ITEM_TEXT, ITEM_VIDEO, ITEM_VOICE, MSG_BOT, STALE_TOKEN, Account,
                    AccountStore, IlinkClient, IlinkError, wechat_dir, write_private)

log = logging.getLogger(__name__)

CHANNEL = "wechat"
NEW_THREAD_WORDS = {"新对话", "/new", "重新开始", "开始新对话"}
THREAD_IDLE = 6 * 3600   # 隔了这么久再发消息就开一个新对话（网页上也是一个话题一个对话），避免上下文无限变长
TEXT_LIMIT = 3800        # 插件按 4000 字切分，留点余量
TYPING_KEEPALIVE = 5.0   # 插件每 5 秒刷新一次“对方正在输入”
SEEN_MAX = 500

# 只有整条消息就是这些词时才算确认/取消，避免“好的我想换个时间”被当成确认
APPROVE = re.compile(r"^(确认|确定|同意|好的?|可以|是的?|行|嗯|ok|yes|y)[吧啊呀了。．.！!～~\s]*$", re.I)
APPROVE_WITH_CHOICE = re.compile(r"^(?:确认|确定|好的?|可以|选)\s*[,，:：]?\s*(.+?)\s*$", re.I)
REJECT = re.compile(r"^(取消|不|不要|不用了?|算了|再想想|否|no|n)[吧啊呀了。．.！!～~\s]*$", re.I)
TIME_RANGE = re.compile(r"^(\d{1,2})(?:[:：点](\d{2}|半)?)?\s*(?:[-~～到至—]+\s*(\d{1,2})(?:[:：点](\d{2}|半)?)?)?$")

LOGIN_HINTS = {
    "LOGIN_REQUIRED": "需要先登录学校账号",
    "WEBVPN_LOGIN_REQUIRED": "需要先登录学校 WebVPN",
    "MFA_REQUIRED": "学校要求二次验证",
    "CONTACT_REQUIRED": "需要先填写接收通知的手机号",
}


def web_place(url: str) -> str:
    """“去网页上做”的说法：本机地址手机打不开，要说清是哪台电脑。"""
    host = urlparse(url).hostname or ""
    return f"在运行爱小荔的那台电脑上打开 {url}" if host in ("127.0.0.1", "localhost", "::1") else f"打开爱小荔网页 {url}"


@dataclass
class ChatHost:
    """微信通道需要的对话能力，由 web/app.py 提供（和 /api/chat、/api/resume 走的是同一套）。"""
    start: Callable[[str, Any, str], Awaitable[asyncio.Queue | None]]  # (thread_id, inputs, user_id)；None = 这个对话正忙
    pending: Callable[[str, str], Awaitable[tuple[dict | None, bool]]]  # 待确认操作，是否已过期
    touch: Callable[[str, str, str], Awaitable[None]]                  # 记进历史会话列表
    quota: Callable[[str], dict]
    web_url: str


# ------------------------------ 状态文件 ------------------------------ #

class BridgeState:
    """收消息的游标、每个发送者当前的对话和最近的 context_token。context_token 是回复凭证，文件权限 600。"""

    def __init__(self, path: Path | None = None, user_id: str = users.LOCAL) -> None:
        import json

        self.path = path or wechat_dir(user_id) / "state.json"
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (FileNotFoundError, ValueError):
            data = {}
        self.buf: str = data.get("buf") or ""
        self.peers: dict[str, dict[str, Any]] = data.get("peers") or {}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        write_private(self.path, {"buf": self.buf, "peers": self.peers})

    def thread_for(self, peer: str, *, now: float | None = None, fresh: bool = False) -> str:
        now = time.time() if now is None else now
        p = self.peers.setdefault(peer, {})
        if fresh or not p.get("thread") or now - p.get("last", 0) > THREAD_IDLE:
            p["thread"] = f"wx-{secrets.token_hex(6)}"
        p["last"] = now
        return p["thread"]


# ------------------------------ 入站消息 ------------------------------ #

def _item_text(item: dict[str, Any]) -> str | None:
    if item.get("type") == ITEM_TEXT and (item.get("text_item") or {}).get("text") is not None:
        return str(item["text_item"]["text"])
    if item.get("type") == ITEM_VOICE and (item.get("voice_item") or {}).get("text"):
        return str(item["voice_item"]["text"])  # 微信自动转写的语音文字
    return None


def inbound_text(msg: dict[str, Any]) -> str | None:
    """文字或语音转写；引用的消息放在前面当上下文（和插件的 inlineQuoteBody 一样取 title + 正文）。"""
    items = msg.get("item_list") or []
    body = next((t for t in map(_item_text, items) if t), None)
    if body is None:
        return None
    for item in items:
        ref = item.get("ref_msg") or {}
        parts = [ref.get("title", "").strip()] + [_item_text(ref.get("message_item") or {}) or ""]
        quote = " | ".join(p for p in parts if p)
        if quote:
            return f"（引用：{quote[:200]}）\n{body}"
    return body


def has_media(msg: dict[str, Any]) -> bool:
    return any(i.get("type") in (ITEM_IMAGE, ITEM_FILE, ITEM_VIDEO) for i in msg.get("item_list") or [])


# ------------------------------ 出站格式 ------------------------------ #

def plain_text(md: str) -> str:
    """微信不渲染 Markdown：去掉标记、保留内容。"""
    out: list[str] = []
    for line in md.replace("\r\n", "\n").split("\n"):
        s = line.rstrip()
        if s.strip().startswith("```"):
            continue
        if re.fullmatch(r"\s*\|?\s*:?-{3,}:?\s*(\|\s*:?-{3,}:?\s*)*\|?\s*", s) or re.fullmatch(r"\s*([-*_]\s*){3,}", s):
            continue  # 表格分隔行、分割线
        if s.lstrip().startswith("|"):
            s = "  ".join(c.strip() for c in s.strip().strip("|").split("|"))
        s = re.sub(r"^\s{0,3}#{1,6}\s*", "", s)
        s = re.sub(r"^\s*>\s?", "", s)
        s = re.sub(r"^(\s*)[-*+]\s+", r"\1· ", s)
        s = re.sub(r"\[([^\]]+)\]\((\S+?)\)", lambda m: m[2] if m[1] == m[2] else f"{m[1]} {m[2]}", s)
        s = re.sub(r"(\*\*|__)(.+?)\1", r"\2", s)
        s = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"\1", s)
        s = re.sub(r"`([^`]+)`", r"\1", s)
        out.append(s)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(out)).strip()


def split_text(text: str, limit: int = TEXT_LIMIT) -> list[str]:
    """按段落切成多条消息；单段太长再硬切。"""
    chunks, cur = [], ""
    for para in text.split("\n\n"):
        while len(para) > limit:
            if cur:
                chunks.append(cur)
                cur = ""
            chunks.append(para[:limit])
            para = para[limit:]
        candidate = f"{cur}\n\n{para}" if cur else para
        if len(candidate) > limit:
            chunks.append(cur)
            cur = para
        else:
            cur = candidate
    if cur:
        chunks.append(cur)
    return [c for c in chunks if c.strip()]


def notice_board_text(a: dict[str, Any]) -> str:
    lines = [f"【{a.get('topic') or '通知'}】"]
    if a.get("summary"):
        lines.append(a["summary"])
    for g in a.get("groups") or []:
        items = g.get("items") or []
        if not items:
            continue
        lines.append(f"\n▍{g.get('name') or ''}")
        for i, c in enumerate(items, 1):
            head = f"{i}. {c.get('title', '')}" + (f"（截止 {c['deadline']}）" if c.get("deadline") else "")
            lines.append(head)
            if c.get("summary"):
                lines.append(f"   {c['summary']}")
            lines += [f"   · {p}" for p in c.get("key_points") or []]
            if c.get("action"):
                lines.append(f"   → {c['action']}")
            if c.get("url"):
                lines.append(f"   {c['url']}")
    if a.get("tip"):
        lines.append(f"\n{a['tip']}")
    return "\n".join(lines)


def recharge_text(a: dict[str, Any]) -> str:
    from ..campus.recharge import PAY_STEPS, PAY_URL

    where = " ".join(str(x) for x in (a.get("building"), a.get("room")) if x)
    return (f"【电费充值】{where}\n在微信里点开这个链接充值（学校校园卡服务大厅，付款由你自己完成）：\n{PAY_URL}\n"
            f"也可以：{PAY_STEPS}")


def free_ranges(slots: list[dict[str, Any]]) -> list[str]:
    out: list[list[str]] = []
    for s in slots:
        if out and out[-1][1] == s["start"]:
            out[-1][1] = s["end"]
        else:
            out.append([s["start"], s["end"]])
    return [f"{a}-{b}" for a, b in out]


def _hhmm(h: str, m: str | None) -> str:
    return f"{int(h):02d}:{'30' if m == '半' else (m or '00')}"


def parse_slots(arg: str, preview: dict[str, Any]) -> list[int] | str | None:
    """“14:00-15:30”“14点到15点半”“14:00”→ 格号列表；不像时间返回 None；像时间但不能约返回原因。"""
    m = TIME_RANGE.match(arg.replace(" ", ""))
    if not m:
        return None
    start = _hhmm(m[1], m[2])
    free = preview.get("freeSlots") or []
    if m[3]:
        end = _hhmm(m[3], m[4])
        chosen = [s for s in free if s["start"] >= start and s["end"] <= end]
    else:
        end = None
        chosen = [s for s in free if s["start"] == start]
    ranges = "、".join(free_ranges(free)) or "无"
    contiguous = all(a["end"] == b["start"] for a, b in zip(chosen, chosen[1:]))
    if not chosen or chosen[0]["start"] != start or (end and chosen[-1]["end"] != end) or not contiguous:
        return f"{start}{'-' + end if end else ''} 不全是空闲时段。可约：{ranges}"
    limit = preview.get("maxSlotsPerDay") or 4
    if len(chosen) > limit:
        return f"每天最多约 {limit} 个半小时（{limit * 30} 分钟），请缩短一点。可约：{ranges}"
    return [s["index"] for s in chosen]


def parse_decision(text: str, pending: dict[str, Any]) -> dict[str, Any] | str | None:
    """把回复解释成卡片上的操作：dict = 和 /api/resume 一样的决定；str = 选择有误，原样回给用户；None = 不是在回应确认。"""
    t = text.strip()
    if REJECT.match(t):
        return {"approved": False}
    arg = None
    if not APPROVE.match(t):
        m = APPROVE_WITH_CHOICE.match(t)
        if not m:
            return None
        arg = m[1]
    decision: dict[str, Any] = {"approved": True}
    used = False
    for a in pending.get("actions") or []:
        p = a.get("preview") or {}
        if a.get("tool") == "library_prebook_confirm" and p.get("pickupOptions"):
            opts = p["pickupOptions"]
            if arg is not None:
                if not arg.isdigit():
                    return None
                n = int(arg)
                if not 1 <= n <= len(opts):
                    return f"取书地点的序号是 1 到 {len(opts)}，请回复「确认 序号」"
                decision["pickup"], used = opts[n - 1]["value"], True
            elif not p.get("pickupId"):
                return "请回复「确认 序号」选一个取书地点"
        elif a.get("tool") == "booth_reserve_confirm" and p.get("freeSlots"):
            if arg is not None:
                slots = parse_slots(arg, p)
                if slots is None:
                    return None
                if isinstance(slots, str):
                    return slots
                decision["slots"], used = slots, True
            elif not p.get("selectedSlots"):
                return "请回复「确认 14:00-15:00」这样的时段（半小时一格）"
        elif a.get("tool") == "library_renew_confirm" and p.get("books"):
            opts = [b["barcode"] for b in p["books"] if b.get("renewable")]
            if arg is not None:
                if re.fullmatch(r"全部|所有|都续", arg):
                    decision["books"], used = opts, True
                else:
                    nums = re.split(r"[\s,，、]+", arg.strip())
                    if not all(n.isdigit() for n in nums):
                        return None
                    if not all(1 <= int(n) <= len(opts) for n in nums):
                        return f"书的序号是 1 到 {len(opts)}，请回复「确认 1,2」或「确认 全部」"
                    decision["books"], used = [opts[int(n) - 1] for n in dict.fromkeys(nums)], True
            elif not p.get("selected"):
                return "请回复「确认 序号」选要续借的书（多本用逗号隔开），或「确认 全部」"
        elif a.get("tool") == "lms_makeup_confirm" and p.get("students"):
            opts = [st["id"] for st in p["students"]]
            if arg is not None:
                nums = re.split(r"[\s,，、]+", arg.strip())
                if not all(n.isdigit() for n in nums):
                    return None
                if not all(1 <= int(n) <= len(opts) for n in nums):
                    return f"学生的序号是 1 到 {len(opts)}，请回复「确认 1,2」这样的序号"
                decision["students"], used = [opts[int(n) - 1] for n in dict.fromkeys(nums)], True
            elif not p.get("selected"):
                return "请回复「确认 序号」选要开补交的学生（多个用逗号隔开）"
    if arg is not None and not used:
        return None  # “确认 xxx”但这个操作没有可选的东西：当成普通消息交给模型
    return decision


def confirm_text(action: dict[str, Any]) -> str:
    """和网页确认卡片（app.js confirmRows / addConfirm）显示同样的内容。"""
    tool, p = action.get("tool"), action.get("preview")
    if not p:
        return "【确认】没有找到这个操作的预览，服务端会拒绝执行，请让我重新查一次。"
    if tool == "library_prebook_cancel_confirm":
        head, rows = "确认取消这条预借？", [("图书", p.get("title")), ("取书地点", p.get("pickup")),
                                            ("提交日期", p.get("submittedAt")), ("状态", p.get("status"))]
        note = "取消后馆员不会再为你取书；之后还需要的话可以重新预借。"
    elif tool == "library_prebook_confirm":
        head, rows = "确认预借这本书", [("图书", p.get("book")), ("通知手机", p.get("phone")), ("通知邮箱", p.get("email"))]
        note = "馆员会把书送到取书地点。收到到书通知后请在 3 天内去取，违约三次会被暂停预借资格 30 天。"
    elif tool == "library_renew_confirm":
        head, rows = "确认续借", []
        note = p.get("note") or "每本书在一个借期内只能续借一次，续借后不能撤销。"
    elif tool == "lms_makeup_confirm":
        head, rows = "确认开放补交", [("课程", p.get("course")), ("作业", p.get("homework")), ("原截止", p.get("originalDeadline")),
                                     ("补交截止", p.get("deadline")), ("没找到", "、".join(p.get("notFound") or []))]
        note = "提交后选中的学生在截止时间前可以补交这次作业。"
    elif tool == "booth_reserve_confirm":
        sel = [s for s in p.get("freeSlots") or [] if s["index"] in set(p.get("selectedSlots") or [])]
        when = f"{sel[0]['start']}-{sel[-1]['end']}" if sel else p.get("time")
        head, rows = "确认预约", [("空间", p.get("booth")), ("位置", p.get("location")), ("日期", p.get("date")),
                                 ("时段", when), ("年级", p.get("grade")), ("联系手机", p.get("phone"))]
        note = "提交后立即生效。请在预约时段内入场，预约结束仍未入场算爽约，一个月内爽约三次会被禁约 30 天。"
    elif tool == "booth_cancel_confirm":
        head, rows = "确认取消这条预约？", [("空间", p.get("boothName")), ("日期", p.get("date")),
                                            ("时段", "、".join(p.get("slots") or [])), ("状态", p.get("statusName") or p.get("status"))]
        note = "取消后名额会释放给其他同学。"
    elif tool == "sports_cancel_confirm":
        head, rows = "确认取消这条预约？", [("项目", " · ".join(x for x in (p.get("campus"), p.get("project")) if x)),
                                            ("场地", p.get("field")), ("时间", p.get("timeRange")),
                                            ("状态", " / ".join(x for x in (p.get("status"), p.get("payState")) if x)),
                                            ("订单号", p.get("orderNo"))]
        note = ("这笔预约已经付过款，退款以学校规则为准。" if p.get("paid") else "") + "取消后名额会释放给其他同学。"
    else:
        slot = p.get("selected") or {}
        head, rows = "确认预约", [("校区", p.get("campus")), ("项目", p.get("venue")), ("方式", p.get("mode")),
                                 ("场地", p.get("field")), ("日期", p.get("date")), ("时段", slot.get("label")),
                                 ("剩余", slot.get("remaining"))]
        note = "提交后需要在学校页面付款。"
    lines = [f"【{head}】"] + [f"{k}：{v}" for k, v in rows if v not in (None, "")]

    reply = "回复「确认」提交，回复「取消」放弃。"
    if tool == "library_prebook_confirm" and p.get("pickupOptions"):
        lines.append("取书地点：")
        for i, o in enumerate(p["pickupOptions"], 1):
            lines.append(f"  {i}. {o.get('name')}" + ("（默认）" if o.get("value") == p.get("pickupId") else ""))
        reply = ("回复「确认」用默认地点，或「确认 序号」换一个；回复「取消」放弃。" if p.get("pickupId")
                 else "回复「确认 序号」选取书地点；回复「取消」放弃。")
    elif tool == "library_renew_confirm" and p.get("books"):
        sel, n = set(p.get("selected") or []), 0
        for b in p["books"]:
            due = f"应还 {b.get('dueDate')}"
            if b.get("renewable"):
                n += 1
                lines.append(f"  {n}. 《{b.get('title')}》{due}" + ("（已选）" if b["barcode"] in sel else ""))
            else:
                lines.append(f"  ×《{b.get('title')}》{due}，{b.get('reason') or '不能续借'}")
        reply = ("回复「确认」续借已选的书，或「确认 1,2」「确认 全部」换选择；回复「取消」放弃。" if sel
                 else "回复「确认 序号」选要续借的书（多本用逗号隔开），或「确认 全部」；回复「取消」放弃。")
    elif tool == "lms_makeup_confirm" and p.get("students"):
        sel = set(p.get("selected") or [])
        for n, st in enumerate(p["students"], 1):
            lines.append(f"  {n}. {st.get('name')}（{st.get('status') or ('已交' if st.get('submitted') else '未交')}"
                         + (f"，补交至 {st['makeupUntil']}" if st.get("makeupUntil") else "") + "）" + ("（已选）" if st["id"] in sel else ""))
        reply = ("回复「确认」给已选的学生开补交，或「确认 1,2」换选择；要改截止时间就直接告诉我；回复「取消」放弃。" if sel
                 else "回复「确认 序号」选学生（多个用逗号隔开）；要改截止时间就直接告诉我；回复「取消」放弃。")
    elif tool == "booth_reserve_confirm" and p.get("freeSlots"):
        limit = p.get("maxSlotsPerDay") or 4
        lines.append(f"可约时段：{'、'.join(free_ranges(p['freeSlots']))}（半小时一格，连续最多 {limit} 格）")
        reply = ("回复「确认」按上面的时段提交，或「确认 14:00-15:00」换时段；回复「取消」放弃。" if p.get("selectedSlots")
                 else "回复「确认 14:00-15:00」这样的时段提交；回复「取消」放弃。")
    return "\n".join(lines + [note, reply])


# ------------------------------ 通道 ------------------------------ #

class WeChatBridge:
    def __init__(self, client: IlinkClient, account: Account, host: ChatHost, *,
                 state: BridgeState | None = None, user_id: str = users.LOCAL) -> None:
        self.client, self.account, self.host = client, account, host
        self.state = state or BridgeState(user_id=user_id)
        self.user_id = user_id
        # 配置的公开地址优先；其次是用户当初绑定时所在的网址；都没有就是本机地址
        self.web_url = os.environ.get("SZU_AGENT_PUBLIC_URL") or account.web_url or host.web_url
        self.locks: dict[str, asyncio.Lock] = {}
        self.seen: OrderedDict[str, None] = OrderedDict()
        self.tasks: set[asyncio.Task] = set()
        self.tickets: dict[str, str] = {}
        self.stale = False  # 微信返回 -14：这个 bot 的登录失效了（同一个微信在别处重新绑定会把旧 bot 顶掉）

    # ---- 收消息 ----

    async def run(self) -> None:
        """长轮询收消息。失败重试：连续 3 次失败后等 30 秒（和插件的 monitor 一样）；凭证失效时等一小时再试。"""
        try:
            await self.client.notify(True)
        except Exception as exc:  # noqa: BLE001  通知失败不影响收消息
            log.warning("微信 notifystart 失败：%s", type(exc).__name__)
        timeout, failures = 35.0, 0
        log.info("微信通道已启动（bot=%s）", self.account.bot_id)
        try:
            while True:
                try:
                    resp = await self.client.get_updates(self.state.buf, timeout)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    failures += 1
                    log.warning("微信收消息失败（%d）：%s", failures, type(exc).__name__)
                    await asyncio.sleep(30 if failures >= 3 else 2)
                    continue
                if (ms := resp.get("longpolling_timeout_ms")) and ms > 0:
                    timeout = ms / 1000
                code = resp.get("errcode") or resp.get("ret") or 0
                if code:
                    if code == STALE_TOKEN:
                        self.stale = True
                        log.error("微信登录已失效：请重新运行 szu-agent wechat login（一小时后自动再试）")
                        await asyncio.sleep(3600)
                    else:
                        failures += 1
                        log.warning("微信收消息返回错误码 %s（%d）", code, failures)
                        await asyncio.sleep(30 if failures >= 3 else 2)
                    continue
                failures = 0
                self.stale = False
                if resp.get("get_updates_buf"):
                    self.state.buf = resp["get_updates_buf"]
                    self.state.save()
                for msg in resp.get("msgs") or []:
                    self.dispatch(msg)
        finally:
            for task in list(self.tasks):
                task.cancel()
            try:
                await self.client.notify(False)
            except Exception:  # noqa: BLE001
                pass

    def dispatch(self, msg: dict[str, Any]) -> asyncio.Task:
        """每条消息一个任务：一轮对话可能要几十秒，不能挡住后面的消息；同一个人的消息由锁保证按顺序处理。"""
        task = asyncio.create_task(self.handle(msg))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)
        return task

    async def handle(self, msg: dict[str, Any]) -> None:
        if msg.get("message_type") == MSG_BOT:
            return
        mid = str(msg.get("message_id") or msg.get("seq") or "")
        if mid:
            if mid in self.seen:
                return  # 重复投递
            self.seen[mid] = None
            while len(self.seen) > SEEN_MAX:
                self.seen.popitem(last=False)
        peer = msg.get("from_user_id") or ""
        if peer != self.account.owner_id:
            log.info("忽略非绑定用户的微信消息")  # 不记 id 和内容
            return
        ctx = msg.get("context_token")
        if ctx:
            self.state.peers.setdefault(peer, {})["ctx"] = ctx
        lock = self.locks.setdefault(peer, asyncio.Lock())
        async with lock:
            try:
                await self._handle(peer, msg, ctx or self.state.peers.get(peer, {}).get("ctx"))
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                log.exception("处理微信消息失败")
                await self.reply(peer, ctx, f"出了点问题，没能完成（{type(exc).__name__}），可以再发一次试试。")

    async def _handle(self, peer: str, msg: dict[str, Any], ctx: str | None) -> None:
        text = inbound_text(msg)
        if not text or not text.strip():
            if has_media(msg):
                await self.reply(peer, ctx, "目前在微信里只能看文字和语音（语音会自动转成文字），图片和文件还不支持。")
            return
        text = text.strip()[:2000]  # 和 /api/chat 的长度上限一致
        if text in NEW_THREAD_WORDS:
            self.state.thread_for(peer, fresh=True)
            self.state.save()
            await self.reply(peer, ctx, "好的，开始新对话。")
            return

        thread = self.state.thread_for(peer)
        self.state.save()
        pending, stale = await self.host.pending(thread, self.user_id)
        if pending:
            decision = parse_decision(text, pending)
            if decision is not None:
                if stale:
                    await self.reply(peer, ctx, "这个操作已经过期了（超过 10 分钟没确认），请重新告诉我要做什么。")
                elif isinstance(decision, str):
                    await self.reply(peer, ctx, decision)
                else:
                    await self.turn(peer, ctx, thread, Command(resume={"reason": None, "pickup": None, "slots": None, **decision}))
                return
            # 不是在回应确认：和网页上“没点卡片就发新消息”一样，那个操作记为未执行，交给模型

        q = self.host.quota(self.user_id)
        if q.get("exhausted"):
            await self.reply(peer, ctx, f"今天的额度（¥{q['limitCny']:g}）用完了，北京时间明天 0 点恢复。")
            return
        await self.host.touch(thread, text, self.user_id)
        await self.turn(peer, ctx, thread, {"messages": [HumanMessage(text, additional_kwargs={"channel": CHANNEL})]})

    # ---- 一轮对话 ----

    async def turn(self, peer: str, ctx: str | None, thread: str, inputs: Any) -> None:
        queue = await self.host.start(thread, inputs, self.user_id)
        if queue is None:
            await self.reply(peer, ctx, "上一条消息还在处理中（可能是在网页上发的），稍等一下再发。")
            return
        typing = asyncio.create_task(self._typing(peer, ctx))
        try:
            parts = await self.collect(queue)
        finally:
            typing.cancel()
        await self._stop_typing(peer)
        await self.reply(peer, ctx, "\n\n".join(parts) or "这次没有生成回复，可以换个说法再试试。")

    async def collect(self, queue: asyncio.Queue) -> list[str]:
        """把一轮的事件按顺序整理成要发的文字段落。"""
        parts: list[str] = []
        ui_calls: dict[str, dict[str, Any]] = {}
        hints: list[str] = []
        confirm: dict[str, Any] | None = None
        while True:
            ev = await queue.get()
            kind = ev.get("type")
            if kind == "done":
                break
            if kind == "message" and ev.get("text"):
                parts.append(plain_text(ev["text"]))
            elif kind == "tool_start" and ev.get("name") in ("show_notice_board", "show_recharge_card"):
                ui_calls[ev["id"]] = ev
            elif kind == "tool_end":
                call = ui_calls.pop(ev.get("id"), None)
                if call and ev.get("ok"):  # 参数没通过校验时 ok=false，模型会修正后重试，这次不发
                    render = notice_board_text if call["name"] == "show_notice_board" else recharge_text
                    parts.append(render(call.get("args") or {}))
                if (code := ev.get("code")) in LOGIN_HINTS:
                    hint = (f"{LOGIN_HINTS[code]}：密码和验证码不能在微信里输入，请{web_place(self.web_url)} 完成。"
                            "网页和微信是同一个爱小荔账号，那边弄好后回来跟我说「好了」。")
                    if hint not in hints:
                        hints.append(hint)
                if ev.get("booking"):
                    hints.append(f"付款要在学校页面完成：请{web_place(self.web_url)}，"
                                 "这个对话在“历史”里，付款卡片上有付款按钮。未支付的预约会被学校自动取消。")
            elif kind == "confirm":
                confirm = ev
            elif kind == "error":
                parts.append("出了点问题，没能完成，可以再发一次试试。")
                log.warning("微信对话出错：%s", str(ev.get("message"))[:200])
        parts += hints
        if confirm:
            parts += [confirm_text(a) for a in confirm.get("actions") or []]
        return parts

    # ---- 发消息 ----

    async def reply(self, peer: str, ctx: str | None, text: str) -> None:
        for chunk in split_text(text):
            try:
                await self.client.send_text(peer, chunk, ctx)
            except Exception as exc:  # noqa: BLE001
                log.warning("微信回复发送失败：%s", exc.message if isinstance(exc, IlinkError) else type(exc).__name__)
                return

    async def push(self, text: str, *, window: float, now: float | None = None) -> str:
        """主动发一条（定时提醒用），返回结果码。

        2026-11-30 实测（channels/probe.py）：用户最近发过消息时，带最新令牌或不带令牌都能送达；
        bot 被顶掉后接口返回 -14；新绑定的 bot 在用户发第一条消息前，接口返回成功但手机收不到。
        所以只在“用户 window 秒内给 bot 发过消息”时发，超出窗口就不发（接口成功也不代表送达）。"""
        now = time.time() if now is None else now
        if self.stale:
            return "stale"
        peer = self.account.owner_id
        p = self.state.peers.get(peer) or {}
        if not p.get("last") or now - p["last"] > window:
            return "outside_window"
        for chunk in split_text(text):
            try:
                data = await self.client.send_raw(peer, chunk, p.get("ctx"))
            except Exception as exc:  # noqa: BLE001
                log.warning("微信主动消息发送失败：%s", type(exc).__name__)
                return "error"
            code = data.get("errcode") or data.get("ret") or 0
            if code == STALE_TOKEN:
                self.stale = True
                return "stale"
            if code:
                return f"error:{code}"
        return "sent"

    async def _typing(self, peer: str, ctx: str | None) -> None:
        """“对方正在输入”，一轮对话期间每 5 秒刷新。只是体验优化：任何失败都静默放弃。"""
        try:
            ticket = await self.client.typing_ticket(peer, ctx)
            if not ticket:
                return
            self.tickets[peer] = ticket
            while True:
                await self.client.send_typing(peer, ticket, True)
                await asyncio.sleep(TYPING_KEEPALIVE)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            return

    async def _stop_typing(self, peer: str) -> None:
        if ticket := self.tickets.pop(peer, None):
            try:
                await self.client.send_typing(peer, ticket, False)
            except Exception:  # noqa: BLE001
                pass


# ------------------------------ 网页上绑定 ------------------------------ #

BIND_TTL = 10 * 60   # 一次绑定流程最长保留多久（ilink.login 自己 8 分钟就超时）
FIRST_QR_WAIT = 20.0
PIN_WAIT = 5 * 60


class BindFlow:
    """网页上的一次扫码绑定：在后台任务里跑 ilink.login，网页轮询状态、提交手机上显示的数字。

    状态：starting → wait（二维码已出）→ scanned → [need_pin → checking] → confirmed / already / failed
    bindId 随机，只发给发起绑定的浏览器；查询时还要核对是不是同一个用户。"""

    def __init__(self, user_id: str, web_url: str = "") -> None:
        self.id = secrets.token_urlsafe(16)
        self.user_id, self.web_url = user_id, web_url
        self.created = time.monotonic()
        self.state, self.error = "starting", None
        self.link: str | None = None
        self.qr_version, self._svg = 0, ""
        self.pin: asyncio.Future | None = None
        self.pin_tries = 0
        self.first_qr = asyncio.Event()
        self.task: asyncio.Task | None = None

    def show_qr(self, link: str) -> None:
        self.link, self.state = link, "wait"
        self.qr_version += 1
        self._svg = ""
        self.first_qr.set()

    def scanned(self) -> None:
        if self.state in ("wait", "starting"):
            self.state = "scanned"

    async def ask_pin(self) -> str:
        self.pin_tries += 1
        self.state = "need_pin"
        self.pin = asyncio.get_running_loop().create_future()
        try:
            return await asyncio.wait_for(self.pin, PIN_WAIT)
        except asyncio.TimeoutError:
            raise IlinkError("LOGIN_EXPIRED", "等待输入数字超时，请重新绑定") from None

    def submit_pin(self, code: str) -> bool:
        if self.state != "need_pin" or self.pin is None or self.pin.done():
            return False
        self.pin.set_result(code)
        self.state = "checking"
        return True

    def view(self) -> dict[str, Any]:
        from ..campus.recharge import qr_svg

        if self.link and not self._svg:
            self._svg = qr_svg(self.link)
        out: dict[str, Any] = {"bindId": self.id, "state": self.state, "qrVersion": self.qr_version}
        if self.link and self.state in ("wait", "scanned", "need_pin", "checking"):
            out.update(link=self.link, qrSvg=self._svg)
        if self.state == "need_pin":
            out["pinRetry"] = self.pin_tries > 1  # 又要数字 = 上次的不对
        if self.error:
            out["error"] = self.error
        return out


class WeChatManager:
    """所有用户的微信 bot：启动时把已绑定的都拉起来；网页上绑定成功就启动这个人的，解绑就停掉。"""

    def __init__(self, host: ChatHost, *, multi: bool, transport: Any = None) -> None:
        self.host, self.multi, self.transport = host, multi, transport
        self.bridges: dict[str, tuple[WeChatBridge, asyncio.Task]] = {}
        self.flows: dict[str, BindFlow] = {}

    def bound_users(self) -> list[str]:
        if not self.multi:
            return [users.LOCAL] if users.wechat_dir(users.LOCAL).joinpath("account.json").exists() else []
        root = users.user_dir(users.LOCAL) / "users"
        return sorted(p.parent.parent.name for p in root.glob("*/wechat/account.json")
                      if users.valid_user_id(p.parent.parent.name) and p.parent.parent.name != users.LOCAL)

    def start_all(self) -> None:
        for uid in self.bound_users():
            if (acc := AccountStore(uid).load()) is not None:
                self.start(uid, acc)

    def start(self, user_id: str, account: Account) -> WeChatBridge:
        old = self.bridges.pop(user_id, None)
        if old:
            old[1].cancel()
        client = IlinkClient(account.bot_token, account.base_url, transport=self.transport)
        bridge = WeChatBridge(client, account, self.host, user_id=user_id)
        self.bridges[user_id] = (bridge, asyncio.create_task(bridge.run()))
        return bridge

    async def stop(self, user_id: str) -> None:
        if entry := self.bridges.pop(user_id, None):
            bridge, task = entry
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await bridge.client.aclose()

    async def unbind(self, user_id: str) -> bool:
        await self.stop(user_id)
        existed = AccountStore(user_id).delete()
        (users.wechat_dir(user_id) / "state.json").unlink(missing_ok=True)
        return existed

    def status(self, user_id: str) -> dict[str, Any]:
        acc = AccountStore(user_id).load() if users.wechat_dir(user_id).exists() else None
        entry = self.bridges.get(user_id)
        return {"bound": acc is not None, "since": acc.created_at if acc else None,
                "running": entry is not None, "stale": bool(entry and entry[0].stale)}

    async def push(self, user_id: str, text: str, *, window: float, now: float | None = None) -> str:
        """定时提醒走这里：这个用户没绑定（或 bot 没在跑）就是 not_bound。"""
        entry = self.bridges.get(user_id)
        if entry is None:
            return "not_bound"
        return await entry[0].push(text, window=window, now=now)

    # ---- 绑定 ----

    def flow(self, bind_id: str, user_id: str) -> BindFlow | None:
        f = self.flows.get(bind_id)
        return f if f is not None and f.user_id == user_id else None  # 别人的 bindId 当作不存在

    async def begin_bind(self, user_id: str, web_url: str = "") -> BindFlow:
        now = time.monotonic()
        for fid, f in list(self.flows.items()):  # 同一个人重新开始，或者过期了：丢掉旧的
            if f.user_id == user_id or now - f.created > BIND_TTL:
                if f.task:
                    f.task.cancel()
                self.flows.pop(fid, None)
        flow = BindFlow(user_id, web_url)
        self.flows[flow.id] = flow
        flow.task = asyncio.create_task(self._run_bind(flow))
        waiter = asyncio.create_task(flow.first_qr.wait())
        await asyncio.wait({waiter, flow.task}, timeout=FIRST_QR_WAIT, return_when=asyncio.FIRST_COMPLETED)
        waiter.cancel()
        if flow.state == "starting":
            flow.state, flow.error = "failed", flow.error or "没有拿到微信绑定二维码，稍后再试"
        return flow

    async def _run_bind(self, flow: BindFlow) -> None:
        store = AccountStore(flow.user_id)
        old = store.load()
        client = IlinkClient(transport=self.transport)
        try:
            account = await ilink.login(client, show_qr=flow.show_qr, ask_pin=flow.ask_pin, on_scanned=flow.scanned,
                                        local_tokens=[old.bot_token] if old else None)
            account.web_url = flow.web_url
            store.save(account)
            self.start(flow.user_id, account)
            flow.state = "confirmed"
        except IlinkError as exc:
            if exc.code == "ALREADY_BOUND" and old is not None:
                flow.state = "already"  # 这个微信已经绑在这个用户的 bot 上了，原来的凭证继续用
                if flow.user_id not in self.bridges:
                    self.start(flow.user_id, old)
            else:
                flow.state, flow.error = "failed", exc.message
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("微信绑定失败：%s", type(exc).__name__)
            flow.state, flow.error = "failed", "连不上微信的绑定服务，稍后再试"
        finally:
            await client.aclose()

    async def aclose(self) -> None:
        for f in self.flows.values():
            if f.task:
                f.task.cancel()
        for uid in list(self.bridges):
            await self.stop(uid)
