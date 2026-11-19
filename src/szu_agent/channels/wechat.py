"""微信通道：iLink 收到的消息交给对话图，图的事件转成纯文本发回微信。

和网页共用同一个对话图、同一个 TurnRunner、同一份历史（微信里的对话在网页“历史会话”里也能看到、接着聊）。
网页上靠卡片完成的事，在微信里这样处理：

  确认卡片   图在 human_review 中断时，按**服务端锁定的预览**（不是模型的转述）生成确认消息，用户回复「确认」/「取消」。
             只有这个对话真的有待确认操作时，「确认」才会被当成确认；带选择的（取书地点、公共空间时段）
             解析成和卡片一样的 {pickup}/{slots}，由图写进工具参数，MCP 工具里还会再校验一次。
  登录/二次验证/手机号  不能在微信里做（密码、验证码不能经过聊天通道），只回网页地址。
  通知面板、充值卡片   把界面工具的参数转成文字；充值给校园卡服务大厅的链接（微信里直接能点开）。
  付款卡片   付款要在学校页面完成，提示去网页上的付款卡片。

身份：只认 iLink 给的发送者 id，并且只听扫码绑定的那个人（account.owner_id），不按消息内容认人。
目前只用于单人模式（user_id=local）；多人模式需要“网页生成一次性绑定码 → 微信里发送”把微信 id 绑到 user_id，还没做。
"""

from __future__ import annotations

import asyncio
import logging
import re
import secrets
import time
from collections import OrderedDict
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable

from langchain_core.messages import HumanMessage
from langgraph.types import Command

from .. import users
from .ilink import (ITEM_FILE, ITEM_IMAGE, ITEM_TEXT, ITEM_VIDEO, ITEM_VOICE, MSG_BOT, STALE_TOKEN, Account,
                    IlinkClient, IlinkError, wechat_dir, write_private)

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

    def __init__(self, path: Path | None = None) -> None:
        import json

        self.path = path or wechat_dir() / "state.json"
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
        self.state = state or BridgeState()
        self.user_id = user_id
        self.locks: dict[str, asyncio.Lock] = {}
        self.seen: OrderedDict[str, None] = OrderedDict()
        self.tasks: set[asyncio.Task] = set()
        self.tickets: dict[str, str] = {}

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
                        log.error("微信登录已失效：请重新运行 szu-agent wechat login（一小时后自动再试）")
                        await asyncio.sleep(3600)
                    else:
                        failures += 1
                        log.warning("微信收消息返回错误码 %s（%d）", code, failures)
                        await asyncio.sleep(30 if failures >= 3 else 2)
                    continue
                failures = 0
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
                    hint = (f"{LOGIN_HINTS[code]}：微信里不能输入密码和验证码，请在电脑上打开爱小荔网页"
                            f"（{self.host.web_url}）完成，然后回来跟我说「好了」。")
                    if hint not in hints:
                        hints.append(hint)
                if ev.get("booking"):
                    hints.append(f"付款要在学校页面完成：请在电脑上打开爱小荔网页（{self.host.web_url}），"
                                 "这个对话在“历史会话”里，付款卡片上有付款按钮。未支付的预约会被学校自动取消。")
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
