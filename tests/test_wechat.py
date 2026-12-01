"""微信通道：iLink 协议请求格式、扫码绑定状态机、确认回复解析、文字渲染，以及经过真实对话图的完整流程。

协议细节对照 Tencent/openclaw-weixin 的 docs/protocol_zh_CN.md（见 channels/ilink.py 顶部注释）。
"""

from __future__ import annotations

import asyncio
import base64
import json
import os
import stat
import sys
import time

import httpx
import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from szu_agent.agent.profile import ProfileStore
from szu_agent.channels import ilink
from szu_agent.channels.ilink import Account, AccountStore, IlinkClient, IlinkError, client_version, random_uin
from szu_agent.channels.wechat import (BridgeState, ChatHost, WeChatBridge, confirm_text, inbound_text,
                                       notice_board_text, parse_decision, plain_text, split_text)
from szu_agent.web.app import create_app

from .conftest import ScriptedChatModel, ai_tool_call
from .test_e2e import confirm_with_token_from_history

OWNER = "owner@im.wechat"
RESERVE = {"campus": "粤海校区", "project": "羽毛球", "date": "2026-11-15", "slot": "20:00-21:00", "field": "羽毛球场 A4"}


def text_msg(mid: int, text: str, *, sender: str = OWNER, ctx: str = "ctx") -> dict:
    return {"message_id": mid, "from_user_id": sender, "message_type": 1, "context_token": ctx,
            "item_list": [{"type": 1, "text_item": {"text": text}}]}


# ------------------------------ 协议 ------------------------------ #

def test_header_encodings():
    assert client_version("2.4.10") == 0x0002040A
    assert client_version("1.0.11") == 65547  # 插件源码注释里的例子
    assert base64.b64decode(random_uin()).decode().isdigit()


async def test_send_text_request_format():
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return httpx.Response(200, json={"ret": 0})

    client = IlinkClient("tok", "https://ilink.test", transport=httpx.MockTransport(handler))
    await client.send_text(OWNER, "你好", "ctx-1")
    req = seen[0]
    assert str(req.url) == "https://ilink.test/ilink/bot/sendmessage"
    assert req.headers["Authorization"] == "Bearer tok" and req.headers["AuthorizationType"] == "ilink_bot_token"
    assert req.headers["iLink-App-Id"] == "bot" and req.headers["iLink-App-ClientVersion"] == str(0x0002040A)
    body = json.loads(req.content)
    # 前三段必须是插件版本，宿主版本放后缀（协议文档“插件版本号”）
    assert body["base_info"]["channel_version"].startswith("2.4.10/")
    msg = body["msg"]
    assert msg["to_user_id"] == OWNER and msg["context_token"] == "ctx-1"
    assert msg["message_type"] == 2 and msg["message_state"] == 2
    assert msg["item_list"] == [{"type": 1, "text_item": {"text": "你好"}}]

    client = IlinkClient("tok", transport=httpx.MockTransport(lambda r: httpx.Response(200, json={"ret": -2})))
    with pytest.raises(IlinkError):
        await client.send_text(OWNER, "x", None)


async def test_get_updates_client_timeout_is_empty_result():
    def handler(req):
        raise httpx.ReadTimeout("slow", request=req)

    client = IlinkClient("tok", transport=httpx.MockTransport(handler))
    assert await client.get_updates("cursor") == {"ret": 0, "msgs": [], "get_updates_buf": "cursor"}


async def test_login_state_machine_with_pin_and_refresh():
    """wait → need_verifycode（下一次轮询才带数字）→ scaned（之后不再带）→ expired 换码 → scaned_but_redirect → confirmed。"""
    statuses = iter([
        {"status": "wait"},
        {"status": "need_verifycode"},
        {"status": "scaned"},
        {"status": "expired"},
        {"status": "scaned_but_redirect", "redirect_host": "redirect.ilink.test"},
        {"status": "confirmed", "bot_token": "BT", "ilink_bot_id": "bot1", "ilink_user_id": OWNER,
         "baseurl": "https://api.ilink.test/"},
    ])
    polls, qr_bodies = [], []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("get_bot_qrcode"):
            assert req.url.params["bot_type"] == "3" and "Authorization" not in req.headers
            qr_bodies.append(json.loads(req.content))
            return httpx.Response(200, json={"qrcode": f"q{len(qr_bodies)}", "qrcode_img_content": f"https://qr/{len(qr_bodies)}"})
        polls.append((req.url.host, dict(req.url.params)))
        assert "Authorization" not in req.headers and "X-WECHAT-UIN" not in req.headers
        return httpx.Response(200, json=next(statuses))

    shown = []

    async def ask_pin():
        return "123456"

    client = IlinkClient(transport=httpx.MockTransport(handler))
    acc = await ilink.login(client, show_qr=shown.append, ask_pin=ask_pin, local_tokens=["old"])
    assert acc.bot_token == "BT" and acc.owner_id == OWNER and acc.base_url == "https://api.ilink.test"
    assert shown == ["https://qr/1", "https://qr/2"]
    assert qr_bodies[0] == {"local_token_list": ["old"]}  # 本人绑定：没有 base_info、没有 bot_spam_ticket
    params = [p for _, p in polls]
    assert "verify_code" not in params[1]                  # 返回 need_verifycode 的那次本身不带
    assert params[2]["verify_code"] == "123456"            # 下一次带上
    assert "verify_code" not in params[3]                  # scaned 之后不再带
    assert params[4]["qrcode"] == "q2"                      # 过期后换新码
    assert polls[5][0] == "redirect.ilink.test"            # 之后改到 redirect_host 轮询


async def test_login_gives_up_after_three_refreshes():
    def handler(req):
        if req.url.path.endswith("get_bot_qrcode"):
            return httpx.Response(200, json={"qrcode": "q", "qrcode_img_content": "c"})
        return httpx.Response(200, json={"status": "expired"})

    async def ask_pin():
        return ""

    shown = []
    with pytest.raises(IlinkError) as e:
        await ilink.login(IlinkClient(transport=httpx.MockTransport(handler)), show_qr=shown.append, ask_pin=ask_pin)
    assert e.value.code == "LOGIN_EXPIRED" and len(shown) == 3  # 第 1 张 + 刷新 2 次，第 3 次过期就停


def test_account_file_is_private_and_token_not_in_repr(home):
    store = AccountStore()
    acc = Account(bot_token="SECRET", bot_id="b", owner_id=OWNER, created_at=1.0)
    store.save(acc)
    assert store.load() == acc
    assert "SECRET" not in repr(acc) and OWNER not in str(acc)
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(store.path).st_mode) == 0o600
    assert store.delete() and store.load() is None


# ------------------------------ 消息解析与渲染 ------------------------------ #

def test_inbound_text_voice_and_quote():
    assert inbound_text(text_msg(1, "你好")) == "你好"
    voice = {"item_list": [{"type": 3, "voice_item": {"text": "明天下雨吗"}}]}
    assert inbound_text(voice) == "明天下雨吗"
    quoted = {"item_list": [{"type": 1, "text_item": {"text": "这个几点截止"},
                             "ref_msg": {"title": "奖学金通知", "message_item": {"type": 1, "text_item": {"text": "12 月申请"}}}}]}
    assert inbound_text(quoted) == "（引用：奖学金通知 | 12 月申请）\n这个几点截止"
    assert inbound_text({"item_list": [{"type": 2, "image_item": {}}]}) is None


def test_plain_text_strips_markdown():
    md = "## 结果\n**A4 场** 可以约，详见 [公告](https://x.cn/1)\n\n| 场地 | 时间 |\n|---|---|\n| A4 | 20:00 |\n- `第一条`\n---"
    assert plain_text(md) == "结果\nA4 场 可以约，详见 公告 https://x.cn/1\n\n场地  时间\nA4  20:00\n· 第一条"


def test_split_text_keeps_paragraphs():
    parts = split_text("a" * 10 + "\n\n" + "b" * 10 + "\n\n" + "c" * 25, limit=22)
    assert parts == ["a" * 10 + "\n\n" + "b" * 10, "c" * 22, "c" * 3]


BOOTH = {"tool": "booth_reserve_confirm", "preview": {
    "booth": "共享琴房 1", "date": "2026-11-20", "maxSlotsPerDay": 4, "selectedSlots": [],
    "freeSlots": [{"index": i, "start": f"{8 + i // 2:02d}:{'30' if i % 2 else '00'}",
                   "end": f"{8 + (i + 1) // 2:02d}:{'30' if (i + 1) % 2 else '00'}"} for i in (0, 1, 2, 3, 6, 7)]}}
PREBOOK = {"tool": "library_prebook_confirm", "preview": {
    "book": "想念地坛", "pickupId": "11", "pickupOptions": [{"value": "11", "name": "南馆"}, {"value": "22", "name": "北馆"}]}}
RENEW = {"tool": "library_renew_confirm", "preview": {"note": "每本书只能续借一次", "selected": ["A1"], "books": [
    {"barcode": "A1", "title": "三体", "dueDate": "2027-01-18", "renewable": True},
    {"barcode": "B2", "title": "Deep learning", "dueDate": "2026-10-31", "renewable": False, "reason": "已逾期，不能续借"},
    {"barcode": "C3", "title": "人生", "dueDate": "2026-12-20", "renewable": True}]}}
SPORTS = {"tool": "sports_reserve_confirm", "preview": {"campus": "粤海校区", "venue": "羽毛球", "field": "A4",
                                                       "selected": {"label": "20:00-21:00"}}}


def test_parse_decision():
    p = {"actions": [SPORTS]}
    assert parse_decision("确认", p) == {"approved": True}
    assert parse_decision("好的！", p) == {"approved": True}
    assert parse_decision("再想想", p) == {"approved": False}
    # 不是在回应确认：交给模型（那个操作记为未执行）
    assert parse_decision("好的我想换个时间", p) is None
    assert parse_decision("确认 明天", p) is None
    assert parse_decision("改成 A5 场", p) is None

    lib = {"actions": [PREBOOK]}
    assert parse_decision("确认", lib) == {"approved": True}            # 用预选的地点（服务端按预览补上）
    assert parse_decision("确认 2", lib) == {"approved": True, "pickup": "22"}
    assert "1 到 2" in parse_decision("确认 5", lib)

    booth = {"actions": [BOOTH]}
    assert "14:00-15:00" in parse_decision("确认", booth)              # 没预选时段：必须说时段
    assert parse_decision("确认 8:00-9:30", booth) == {"approved": True, "slots": [0, 1, 2]}
    assert parse_decision("确认 8点半到9点半", booth) == {"approved": True, "slots": [1, 2]}
    assert parse_decision("确认 11:00", booth) == {"approved": True, "slots": [6]}
    assert "不全是空闲" in parse_decision("确认 9:00-11:30", booth)    # 中间 10:00-11:00 被约了
    assert "可约：08:00-10:00、11:00-12:00" in parse_decision("确认 13:00", booth)

    renew = {"actions": [RENEW]}
    assert parse_decision("确认", renew) == {"approved": True}  # 用预选的（服务端按预览补上）
    assert parse_decision("确认 1,2", renew) == {"approved": True, "books": ["A1", "C3"]}
    assert parse_decision("确认 2", renew) == {"approved": True, "books": ["C3"]}
    assert parse_decision("确认 全部", renew) == {"approved": True, "books": ["A1", "C3"]}
    assert "1 到 2" in parse_decision("确认 3", renew)
    unselected = {"actions": [{**RENEW, "preview": {**RENEW["preview"], "selected": []}}]}
    assert "「确认 序号」" in parse_decision("确认", unselected)


def test_confirm_text_matches_card():
    text = confirm_text(SPORTS)
    assert text.startswith("【确认预约】") and "场地：A4" in text and "时段：20:00-21:00" in text
    assert text.endswith("回复「确认」提交，回复「取消」放弃。")
    lib = confirm_text(PREBOOK)
    assert "1. 南馆（默认）" in lib and "2. 北馆" in lib and "「确认 序号」" in lib
    renew = confirm_text(RENEW)
    assert renew.startswith("【确认续借】") and "1. 《三体》应还 2027-01-18（已选）" in renew
    assert "×《Deep learning》应还 2026-10-31，已逾期" in renew and "2. 《人生》" in renew
    booth = confirm_text(BOOTH)
    assert "可约时段：08:00-10:00、11:00-12:00（半小时一格，连续最多 4 格）" in booth


def test_notice_board_text():
    text = notice_board_text({"topic": "奖学金", "summary": "两条可以申请", "tip": "尽早准备",
                              "groups": [{"name": "现在可以申请", "items": [
                                  {"title": "国家奖学金", "deadline": "2026-12-01", "summary": "8000 元",
                                   "key_points": ["成绩前 10%"], "action": "找辅导员", "url": "https://b/1"}]}]})
    assert text.splitlines()[:2] == ["【奖学金】", "两条可以申请"]
    assert "1. 国家奖学金（截止 2026-12-01）" in text and "   · 成绩前 10%" in text and "   → 找辅导员" in text


async def test_collect_turns_cards_into_text(home):
    host = ChatHost(start=None, pending=None, touch=None, quota=lambda u: {}, web_url="http://localhost:8000")
    bridge = WeChatBridge(IlinkClient("t"), Account("t", "b", OWNER), host, state=BridgeState(home / "s.json"))
    q: asyncio.Queue = asyncio.Queue()
    for ev in [
        {"type": "tool_start", "id": "1", "name": "sports_slots", "args": {}},
        {"type": "tool_end", "id": "1", "name": "sports_slots", "ok": False, "code": "LOGIN_REQUIRED"},
        {"type": "tool_start", "id": "2", "name": "show_recharge_card", "args": {"building": "红榴斋", "room": "101"}},
        {"type": "tool_end", "id": "2", "name": "show_recharge_card", "ok": True},
        {"type": "message", "text": "请先**登录**"},
        {"type": "confirm", "actions": [SPORTS]},
        {"type": "done"},
    ]:
        q.put_nowait(ev)
    parts = await bridge.collect(q)
    assert parts[0].startswith("【电费充值】红榴斋 101") and "weixiao.qq.com" in parts[0]
    assert parts[1] == "请先登录"
    assert "需要先登录学校账号" in parts[2] and "http://localhost:8000" in parts[2] and "密码" in parts[2]
    assert parts[3].startswith("【确认预约】")
    await bridge.client.aclose()


# ------------------------------ 完整流程（真实对话图 + MCP 子进程，假的 iLink 服务） ------------------------------ #

class FakeIlink:
    """假的 iLink 服务：按 bot_token 分开投递消息（多人模式下每个用户一个 bot），记录每条回复是哪个 bot 发的。"""

    def __init__(self) -> None:
        self.inbox: dict[str, list[dict]] = {}
        self.sent: list[dict] = []
        self.typing: list[int] = []
        self.statuses: list[dict] = []       # 扫码绑定时 get_qrcode_status 依次返回的状态
        self.status_params: list[dict] = []
        self.qr_requests: list[dict] = []

    def push(self, msg: dict, token: str = "BT") -> None:
        self.inbox.setdefault(token, []).append(msg)

    async def handler(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path
        token = req.headers.get("Authorization", "").removeprefix("Bearer ")
        if path.endswith("get_qrcode_status"):
            if self.statuses:
                self.status_params.append(dict(req.url.params))
                return httpx.Response(200, json=self.statuses.pop(0))
            await asyncio.sleep(0.05)
            return httpx.Response(200, json={"status": "wait"})
        body = json.loads(req.content or b"{}")
        if path.endswith("get_bot_qrcode"):
            self.qr_requests.append(body)
            return httpx.Response(200, json={"qrcode": "q1", "qrcode_img_content": "https://liteapp.weixin.qq.com/q/test"})
        if path.endswith("getupdates"):
            if self.inbox.get(token):
                return httpx.Response(200, json={"ret": 0, "msgs": [self.inbox[token].pop(0)], "get_updates_buf": "cursor-1"})
            await asyncio.sleep(0.05)
            return httpx.Response(200, json={"ret": 0, "msgs": []})
        if path.endswith("sendmessage"):
            self.sent.append({**body["msg"], "_bot": token})
        elif path.endswith("getconfig"):
            return httpx.Response(200, json={"ret": 0, "typing_ticket": "tt"})
        elif path.endswith("sendtyping"):
            self.typing.append(body["status"])
        return httpx.Response(200, json={"ret": 0})

    def wait_sent(self, n: int, timeout: float = 60) -> list[str]:
        end = time.monotonic() + timeout
        while len(self.sent) < n:
            assert time.monotonic() < end, f"等了 {timeout} 秒只收到 {len(self.sent)} 条回复"
            time.sleep(0.05)
        return [m["item_list"][0]["text_item"]["text"] for m in self.sent]


def wait_state(client, bind_id: str, want: str, timeout: float = 10) -> dict:
    end = time.monotonic() + timeout
    while True:
        v = client.get(f"/api/wechat/bind/{bind_id}").json()
        if v["state"] == want:
            return v
        assert time.monotonic() < end, f"绑定状态停在 {v}"
        time.sleep(0.05)


def test_wechat_reservation_flow_through_graph(logged_in, home):
    """微信里约羽毛球：确认消息来自服务端预览 → 回复「确认」→ 图恢复执行 → 结果和付款提示发回微信。
    只有绑定的人能对话；对话出现在网页历史里；模型看到“来自微信”。"""
    AccountStore().save(Account(bot_token="BT", bot_id="bot1", owner_id=OWNER, created_at=time.time()))
    llm = ScriptedChatModel(script=[
        ai_tool_call("sports_reserve_preview", RESERVE, "c1"),
        confirm_with_token_from_history,
        ai_tool_call("show_notice_board", {"topic": "不该出现", "summary": "x", "groups": [{"name": "g", "items": []}]}, "c9"),  # 不合法：不发
        AIMessage(content="**已提交**，记得付款"),
    ])
    fake = FakeIlink()
    app = create_app(mock=True, llm=llm, profile=ProfileStore(home / "p.json"), wechat=True,
                     public_url="http://localhost:8000", wechat_transport=httpx.MockTransport(fake.handler))
    with TestClient(app) as client:
        fake.push(text_msg(1, "你好", sender="stranger@im.wechat"))
        fake.push(text_msg(2, "约周日晚8点A4羽毛球", ctx="ctx-a"))
        texts = fake.wait_sent(1)
        assert all(m["to_user_id"] == OWNER for m in fake.sent)  # 陌生人的消息被忽略
        assert fake.sent[0]["context_token"] == "ctx-a"
        assert texts[0].startswith("【确认预约】") and "场地：羽毛球场 A4" in texts[0] and "回复「确认」" in texts[0]

        fake.push(text_msg(2, "约周日晚8点A4羽毛球", ctx="ctx-a"))  # 重复投递：不处理
        fake.push(text_msg(3, "确认", ctx="ctx-b"))
        texts = fake.wait_sent(2)
        assert texts[1].startswith("已提交，记得付款")
        assert "付款要在学校页面完成" in texts[1] and "http://localhost:8000" in texts[1]
        assert fake.sent[1]["context_token"] == "ctx-b"
        assert "不该出现" not in texts[1]
        assert 1 in fake.typing and fake.typing[-1] == 2

        human = [m for m in llm.calls[0] if m.type == "human"][-1]
        assert "· 来自微信]" in human.content
        threads = client.get("/api/threads").json()["items"]
        assert [t["title"] for t in threads] == ["约周日晚8点A4羽毛球"] and threads[0]["id"].startswith("wx-")
        assert client.get(f"/api/history/{threads[0]['id']}").json()["pending"] is None

    state = json.loads((home / "wechat" / "state.json").read_text(encoding="utf-8"))
    assert state["buf"] == "cursor-1"
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(home / "wechat" / "state.json").st_mode) == 0o600
    time.sleep(0.2)
    assert len(fake.sent) == 2


def test_bind_from_web_then_chat_in_wechat(logged_in, home):
    """网页上点“在微信里使用”：二维码 → 已扫码 → 手机上的数字填在网页 → 绑定成功，bot 立即开始收消息；解绑后停止。"""
    llm = ScriptedChatModel(script=[AIMessage(content="第 12 周")])
    fake = FakeIlink()
    app = create_app(mock=True, llm=llm, profile=ProfileStore(home / "p.json"), wechat=True,
                     wechat_transport=httpx.MockTransport(fake.handler))
    with TestClient(app) as client:
        assert client.get("/api/meta").json()["wechat"] is True
        assert client.get("/api/wechat").json() == {"bound": False, "since": None, "running": False, "stale": False}

        v = client.post("/api/wechat/bind").json()
        assert v["state"] == "wait" and v["link"] == "https://liteapp.weixin.qq.com/q/test"
        assert v["qrSvg"].startswith("<svg") and v["qrVersion"] == 1
        assert fake.qr_requests == [{"local_token_list": []}]
        bind_id = v["bindId"]
        assert client.post(f"/api/wechat/bind/{bind_id}/pin", json={"code": "12"}).status_code == 409  # 还没要数字

        fake.statuses += [{"status": "scaned"}, {"status": "need_verifycode"}]
        wait_state(client, bind_id, "need_pin")
        assert client.post(f"/api/wechat/bind/{bind_id}/pin", json={"code": "abc"}).status_code == 422
        fake.statuses += [{"status": "scaned"}, {"status": "confirmed", "bot_token": "BT", "ilink_bot_id": "bot1",
                                                 "ilink_user_id": OWNER}]
        assert client.post(f"/api/wechat/bind/{bind_id}/pin", json={"code": "4321"}).json()["state"] == "checking"
        done = wait_state(client, bind_id, "confirmed")
        assert "qrSvg" not in done
        assert fake.status_params[2]["verify_code"] == "4321" and "verify_code" not in fake.status_params[1]  # 数字随下一次轮询交给微信

        acc = AccountStore().load()
        assert acc.owner_id == OWNER and acc.web_url == "http://testserver"  # 记下从哪个网址绑定的
        st = client.get("/api/wechat").json()
        assert st["bound"] and st["running"]

        fake.push(text_msg(1, "现在第几周"))
        assert fake.wait_sent(1) == ["第 12 周"]

        assert client.delete("/api/wechat").json() == {"ok": True, "existed": True}
        assert client.get("/api/wechat").json()["bound"] is False
        assert client.get(f"/api/wechat/bind/{bind_id}").status_code == 200  # 流程记录还在，但 bot 已停
        fake.push(text_msg(2, "还在吗"))
        time.sleep(0.5)
        assert len(fake.sent) == 1


def test_wechat_endpoints_off_by_default(home):
    with TestClient(create_app(mock=True, llm=ScriptedChatModel(script=[]), profile=ProfileStore(home / "p.json"))) as client:
        assert client.get("/api/meta").json()["wechat"] is False
        assert client.get("/api/wechat").status_code == 404
        assert client.post("/api/wechat/bind").status_code == 404


def test_wechat_default_on_only_for_local_real_mode(home, monkeypatch):
    def on(**kw):
        return create_app(llm=ScriptedChatModel(script=[]), profile=ProfileStore(home / "p.json"), **kw).state.wechat_on

    monkeypatch.delenv("SZU_AGENT_WECHAT", raising=False)
    assert on(mock=False) is True       # 自己电脑上用：默认就有入口
    assert on(mock=True) is False       # 演示服务是共用的 local 用户，不能让谁都来绑
    monkeypatch.setenv("SZU_AGENT_WECHAT", "0")
    assert on(mock=False) is False
    monkeypatch.setenv("SZU_AGENT_WECHAT", "1")
    assert on(mock=True) is True
    monkeypatch.delenv("SZU_AGENT_WECHAT")
    monkeypatch.setenv("SZU_AGENT_MULTIUSER", "1")
    monkeypatch.setenv("SZU_AGENT_SECRET", "s")
    assert on(mock=False) is False      # 多人服务器要显式打开


def test_wechat_bind_card_tool(home, monkeypatch):
    """“怎么绑定微信”：界面工具返回绑定状态（按当前用户读，不来自模型参数），没开功能时 NOT_ENABLED；工具定义不随开关变化。"""
    from szu_agent import users
    from szu_agent.agent.ui_tools import make_wechat_tool

    off, on = make_wechat_tool(False), make_wechat_tool(True)
    assert off.name == on.name and off.description == on.description and off.args == on.args == {}  # 共享缓存前缀不变
    assert json.loads(off.invoke({}))["error"]["code"] == "NOT_ENABLED"
    assert json.loads(on.invoke({}))["data"] == {"bound": False}

    monkeypatch.setenv("SZU_AGENT_SECRET", "s")
    ua, ub = users.user_id_for("2099000001"), users.user_id_for("2099000002")
    AccountStore(ua).save(Account(bot_token="BT", bot_id="b", owner_id=OWNER, created_at=time.time()))
    tok = users.current_user.set(ua)
    try:
        assert json.loads(on.invoke({}))["data"]["bound"] is True
    finally:
        users.current_user.reset(tok)
    tok = users.current_user.set(ub)
    try:
        assert json.loads(on.invoke({}))["data"] == {"bound": False}  # B 读不到 A 的绑定
    finally:
        users.current_user.reset(tok)


def test_asking_how_to_bind_opens_card(home):
    llm = ScriptedChatModel(script=[ai_tool_call("wechat_bind_card", {}, "w1"), AIMessage(content="用手机微信扫卡片上的二维码就能绑定")])
    fake = FakeIlink()
    app = create_app(mock=True, llm=llm, profile=ProfileStore(home / "p.json"), wechat=True,
                     wechat_transport=httpx.MockTransport(fake.handler))
    with TestClient(app) as client:
        with client.stream("POST", "/api/chat", json={"thread_id": "t", "message": "怎么在微信里用你"}) as r:
            evs = [json.loads(line[6:]) for line in r.iter_lines() if line.startswith("data: ")]
        assert {"type": "tool_end", "id": "w1", "name": "wechat_bind_card", "ok": True} in evs  # 前端据此弹出绑定卡片
        result = [m for m in llm.calls[1] if m.type == "tool"][-1]
        assert json.loads(result.content)["data"] == {"bound": False}


def test_lms_makeup_confirm_text_and_decision():
    from szu_agent.channels.wechat import confirm_text, parse_decision

    action = {"tool": "lms_makeup_confirm", "preview": {
        "course": "大学计算机", "homework": "实验3", "deadline": "2026-11-27 23:59", "notFound": ["王五"], "selected": [2],
        "students": [{"id": 1, "name": "张伟", "submitted": False}, {"id": 2, "name": "李四", "submitted": False}]}}
    text = confirm_text(action)
    assert "实验3" in text and "2026-11-27 23:59" in text and "王五" in text and "2. 李四（未交）（已选）" in text
    pending = {"actions": [action]}
    assert parse_decision("确认", pending) == {"approved": True}
    assert parse_decision("确认 1,2", pending) == {"approved": True, "students": [1, 2]}
    assert "1 到 2" in parse_decision("确认 3", pending)
    nothing = {"actions": [{**action, "preview": {**action["preview"], "selected": []}}]}
    assert "序号" in parse_decision("确认", nothing)
