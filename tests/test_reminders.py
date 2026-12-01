"""定时提醒：借书到期规则、去重 / 续借 / 归还、调度（先刷新再发、只发一次、登录过期用快照、错过太久作废）、
微信推送窗口和 -14、网页接口。时间全部用固定的北京时间，不依赖运行机器的时区。"""

from __future__ import annotations

import json
from datetime import date, datetime
from types import SimpleNamespace

from fastapi.testclient import TestClient

from szu_agent import users
from szu_agent.campus import CampusError
from szu_agent.channels.ilink import Account
from szu_agent.channels.wechat import BridgeState, WeChatBridge
from szu_agent.reminders import (CST, CUSTOM_GRACE, FIRE_GRACE, Planned, ReminderStore, Scheduler, bj_at, custom_planned,
                                 plan_loan_reminders, refresh_offset)

from .conftest import ScriptedChatModel

DUE = date(2026, 12, 10)


def loans(*books: tuple[str, str]) -> dict:
    return {"current": [{"ctrlno": f"c{i}", "title": t, "borrowedAt": "2026-11-10", "dueDate": d}
                        for i, (t, d) in enumerate(books)], "complete": True}


class FakeCampus:
    def __init__(self, data: dict | None = None) -> None:
        self.data, self.calls, self.error = data or loans(("三体", DUE.isoformat())), 0, None

    async def library_my_loans(self, include_returned: bool = False) -> dict:
        self.calls += 1
        if self.error:
            raise CampusError(self.error, "登录已过期")
        return self.data


def scheduler(store, campus, sent):
    async def push(uid, text):
        sent.append((uid, text))
        return "sent"
    return Scheduler(store, campus_of=lambda uid: campus, user_ids=lambda: ["u1"], push=push)


def statuses(store, uid="u1"):
    with store._connect() as db:
        return {r["key"].split(":")[-1] + "@" + r["key"].split(":")[-2]: r["status"]
                for r in db.execute("SELECT key, status FROM reminders WHERE user_id = ?", (uid,))}


def test_plan_fires_at_9am_beijing_before_due():
    plan = plan_loan_reminders(loans(("三体", "2026-12-10"), ("坏数据", "")))
    assert [datetime.fromtimestamp(p.fire_at, CST).strftime("%m-%d %H:%M") for p in plan] == ["12-07 09:00", "12-09 09:00", "12-10 09:00"]
    assert all(p.expire_at - p.fire_at == FIRE_GRACE for p in plan)
    assert plan[0].key == "loan:c0:2026-11-10:2026-12-10:3" and plan[0].data == {"title": "三体", "dueDate": "2026-12-10", "offset": 3}


def test_sync_dedupes_and_follows_renewal_and_return():
    store = ReminderStore()
    now = bj_at(date(2026, 12, 6), 12)
    assert store.sync("u1", "loan_due", plan_loan_reminders(loans(("三体", "2026-12-10"))), now) == {"added": 3, "cancelled": 0}
    assert store.sync("u1", "loan_due", plan_loan_reminders(loans(("三体", "2026-12-10"))), now) == {"added": 0, "cancelled": 0}
    # 续借：应还日期变了 → 旧的三条取消，按新日期排三条
    assert store.sync("u1", "loan_due", plan_loan_reminders(loans(("三体", "2026-12-24"))), now) == {"added": 3, "cancelled": 3}
    # 还了：剩下的待发提醒全部取消
    assert store.sync("u1", "loan_due", [], now)["cancelled"] == 3
    assert set(statuses(store).values()) == {"cancelled"}
    # 已经过了补发期的不插入（刚开始用时，“前 3 天”早就过了）
    late = bj_at(date(2026, 12, 9), 12)
    assert store.sync("u2", "loan_due", plan_loan_reminders(loans(("三体", "2026-12-10"))), late)["added"] == 2


async def test_scheduler_refreshes_first_then_fires_once():
    store, campus, sent = ReminderStore(), FakeCampus(), []
    s = scheduler(store, campus, sent)
    # 第一次见到这个用户：不等早上 8 点，马上读借阅排提醒
    assert await s.tick(bj_at(date(2026, 12, 6), 7)) == {"refreshed": 1, "fired": 0, "expired": 0}
    assert await s.tick(bj_at(date(2026, 12, 6), 20)) == {"refreshed": 0, "fired": 0, "expired": 0}  # 一天只读一次
    assert campus.calls == 1

    at = bj_at(date(2026, 12, 7), 9)
    assert await s.tick(at) == {"refreshed": 1, "fired": 1, "expired": 0}  # 先刷新（发送前复查），再发
    assert sent == [("u1", "爱小荔提醒\n《三体》3 天后（12月10日）到期\n要续借可以直接回复「续借」。")]
    assert await s.tick(at + 60) == {"refreshed": 0, "fired": 0, "expired": 0}  # 不会重复发
    assert len(sent) == 1

    inbox = store.inbox("u1", at + 60)
    assert inbox["unread"] == 1 and inbox["items"][0]["text"] == "《三体》3 天后（12月10日）到期"
    assert [u["text"] for u in inbox["upcoming"]] == ["《三体》明天（12月10日）到期", "《三体》今天到期"]
    with store._connect() as db:
        assert json.loads(db.execute("SELECT channels FROM reminders WHERE status = 'fired'").fetchone()[0]) == {"web": True, "wechat": "sent"}


async def test_refresh_staggered_after_8am():
    store, campus = ReminderStore(), FakeCampus()
    s = scheduler(store, campus, [])
    await s.tick(bj_at(date(2026, 12, 5), 12))
    day = date(2026, 12, 6)
    await s.tick(bj_at(day, 8) + refresh_offset("u1") - 1)
    assert campus.calls == 1
    await s.tick(bj_at(day, 8) + refresh_offset("u1"))
    assert campus.calls == 2


async def test_renewal_seen_by_morning_refresh_cancels_old_reminder():
    store, campus, sent = ReminderStore(), FakeCampus(), []
    s = scheduler(store, campus, sent)
    await s.tick(bj_at(date(2026, 12, 8), 12))
    campus.data = loans(("三体", "2026-12-24"))  # 用户在别处续借了
    await s.tick(bj_at(date(2026, 12, 9), 9))   # 早上刷新看到新日期：“明天到期”不再发
    assert sent == []
    assert statuses(store)["1@2026-12-10"] == "cancelled" and statuses(store)["3@2026-12-24"] == "pending"


async def test_expired_login_falls_back_to_snapshot_and_says_so():
    store, campus, sent = ReminderStore(), FakeCampus(), []
    s = scheduler(store, campus, sent)
    await s.tick(bj_at(date(2026, 12, 5), 12))
    campus.error = "LOGIN_REQUIRED"
    await s.tick(bj_at(date(2026, 12, 7), 9))
    assert "（按 12月5日 查到的记录。学校登录已过期，续借前需要先在网页上重新登录）" in sent[0][1]
    await s.tick(bj_at(date(2026, 12, 7), 10))
    assert campus.calls == 2  # 失败了当天也不再重试
    assert store.snapshot("u1", "loans")["error"] == "LOGIN_REQUIRED"


async def test_missed_window_expires_instead_of_sending_late():
    store, campus, sent = ReminderStore(), FakeCampus(), []
    s = scheduler(store, campus, sent)
    await s.tick(bj_at(date(2026, 12, 6), 12))
    store.sync("u1", "loan_due", [Planned("x", bj_at(date(2026, 12, 6), 9) - FIRE_GRACE, bj_at(date(2026, 12, 6), 9) - 1,
                                          {"title": "旧", "dueDate": "2026-12-06", "offset": 0})] + plan_loan_reminders(campus.data),
               bj_at(date(2026, 12, 6), 8))  # 模拟服务停机前已经排好、停机期间过期的一条
    assert (await s.fire(bj_at(date(2026, 12, 6), 12)))["expired"] == 1
    assert sent == []


async def test_disabled_user_is_not_read():
    store, campus = ReminderStore(), FakeCampus()
    store.set_setting("u1", "loanDue", False)
    await scheduler(store, campus, []).tick(bj_at(date(2026, 12, 6), 12))
    assert campus.calls == 0


# ------------------------------ 微信推送 ------------------------------ #

class FakeClient:
    def __init__(self, reply: dict | None = None) -> None:
        self.reply, self.sent = reply or {"ret": 0}, []

    async def send_raw(self, to, text, ctx):
        self.sent.append((to, text, ctx))
        return self.reply


def bridge(tmp_path, client, last=None):
    state = BridgeState(path=tmp_path / "state.json")
    if last is not None:
        state.peers["wx-owner"] = {"ctx": "ctx-1", "last": last}
    return WeChatBridge(client, Account(bot_token="t", bot_id="b", owner_id="wx-owner"),
                        SimpleNamespace(web_url="http://x"), state=state)


async def test_bridge_push_only_inside_window(tmp_path):
    client = FakeClient()
    assert await bridge(tmp_path, client).push("hi", window=3600, now=10_000) == "outside_window"  # 从没说过话
    assert await bridge(tmp_path, client, last=10_000 - 3601).push("hi", window=3600, now=10_000) == "outside_window"
    assert client.sent == []
    assert await bridge(tmp_path, client, last=10_000 - 60).push("hi", window=3600, now=10_000) == "sent"
    assert client.sent == [("wx-owner", "hi", "ctx-1")]


async def test_bridge_push_marks_stale_on_minus_14(tmp_path):
    b = bridge(tmp_path, FakeClient({"errcode": -14, "errmsg": "session timeout"}), last=9_990)
    assert await b.push("hi", window=3600, now=10_000) == "stale"
    assert b.stale and await b.push("hi", window=3600, now=10_000) == "stale"
    assert len(b.client.sent) == 1  # 失效后不再发


# ------------------------------ 网页接口 ------------------------------ #

def test_reminder_api_inbox_read_and_disable(home):
    from szu_agent.web.app import create_app

    store = ReminderStore()
    now = datetime.now(CST).timestamp()
    store.sync(users.LOCAL, "loan_due", [
        Planned("a", now - 60, now + 3600, {"title": "三体", "dueDate": "2026-12-10", "offset": 1}),
        Planned("b", now + 86400, now + 90000, {"title": "球状闪电", "dueDate": "2026-12-12", "offset": 0}),
    ], now)
    rid = store.due(now)[0]["id"]
    assert store.claim(rid, now)

    with TestClient(create_app(mock=True, llm=ScriptedChatModel(script=[]))) as client:
        r = client.get("/api/reminders").json()
        assert r["unread"] == 1 and r["items"][0]["title"] == "三体" and r["items"][0]["kind"] == "loan_due"
        assert [u["title"] for u in r["upcoming"]] == ["球状闪电"] and r["settings"] == {"loanDue": True}
        assert client.post("/api/reminders/read", json={"ids": [rid]}).json()["updated"] == 1
        assert client.get("/api/reminders").json()["unread"] == 0
        r = client.put("/api/reminders/settings", json={"loanDue": False}).json()
        assert r["settings"] == {"loanDue": False}
        assert client.get("/api/reminders").json()["upcoming"] == []  # 关掉后没发的一起取消


# ------------------------------ 自定义提醒 ------------------------------ #

import pytest  # noqa: E402

from szu_agent.agent.reminder_tools import make_reminder_tools  # noqa: E402
from szu_agent.reminders import fmt_when, next_occurrence, resolve_when  # noqa: E402

WED_20 = bj_at(date(2026, 12, 2), 20)  # 2026-12-02 是星期三


@pytest.mark.parametrize("kw, want", [
    ({"time": "21:30"}, "12月2日 星期三 21:30"),            # 今天还没到
    ({"time": "8:00"}, "12月3日 星期四 08:00"),             # 今天已经过了 → 明天
    ({"day": "明天", "time": "07:50"}, "12月3日 星期四 07:50"),
    ({"day": "大后天", "time": "12:00"}, "12月5日 星期六 12:00"),
    ({"day": "周三", "time": "21:00"}, "12月2日 星期三 21:00"),   # 今天就是周三、时间未到
    ({"day": "周三", "time": "08:00"}, "12月9日 星期三 08:00"),   # 今天周三但时间过了 → 下一个周三
    ({"day": "星期日", "time": "10:00"}, "12月6日 星期日 10:00"),
    ({"day": "下周一", "time": "08:00"}, "12月7日 星期一 08:00"),
    ({"day": "下周三", "time": "08:00"}, "12月9日 星期三 08:00"),
    ({"day": "2027-01-05", "time": "09:00"}, "1月5日 星期二 09:00"),
    ({"after_minutes": 30}, "12月2日 星期三 20:30"),
])
def test_resolve_when(kw, want):
    assert fmt_when(resolve_when(WED_20, **kw)) == want


@pytest.mark.parametrize("kw, msg", [
    ({"time": "25:00"}, "HH:MM"),
    ({"day": "今天", "time": "08:00"}, "已经过去"),
    ({"day": "2026-12-01", "time": "09:00"}, "已经过去"),
    ({"day": "下下周", "time": "09:00"}, "day 只能是"),
    ({"day": "2028-01-01", "time": "09:00"}, "一年以内"),
])
def test_resolve_when_rejects(kw, msg):
    with pytest.raises(ValueError, match=msg):
        resolve_when(WED_20, **kw)


def test_next_occurrence_follows_plan_not_send_time():
    fri = bj_at(date(2026, 12, 4), 7, 50)
    assert fmt_when(next_occurrence(fri, "daily", fri)) == "12月5日 星期六 07:50"
    assert fmt_when(next_occurrence(fri, "weekdays", fri)) == "12月7日 星期一 07:50"
    assert fmt_when(next_occurrence(fri, "weekly", fri)) == "12月11日 星期五 07:50"
    assert fmt_when(next_occurrence(fri, "daily", fri + 3 * 86400)) == "12月8日 星期二 07:50"  # 停机好几天：跳到 now 之后
    assert next_occurrence(fri, "none", fri) is None


def cfg(uid):
    return {"configurable": {"user_id": uid}}


def test_custom_tools_create_list_cancel(monkeypatch):
    import szu_agent.agent.reminder_tools as rt
    monkeypatch.setattr(rt._time, "time", lambda: WED_20)
    create, listing, cancel = make_reminder_tools(ReminderStore())
    out = create.invoke({"text": "拿快递", "day": "明天", "time": "08:00"}, config=cfg("u1"))
    assert "12月3日 星期四 08:00" in out and "拿快递" in out and "24 小时内在微信" in out
    sid = out.split("编号 ")[1][:6]
    out = create.invoke({"text": "交周报", "day": "周一", "time": "07:50", "repeat": "weekly"}, config=cfg("u1"))
    assert "12月7日 星期一 07:50，之后每周这个时间提醒" in out
    assert "已经过去" in create.invoke({"text": "x", "day": "今天", "time": "08:00"}, config=cfg("u1"))
    assert "不能用 after_minutes" in create.invoke({"text": "x", "after_minutes": 5, "repeat": "daily"}, config=cfg("u1"))
    lines = listing.invoke({}, config=cfg("u1")).splitlines()
    assert lines[0] == f"{sid}：12月3日 星期四 08:00 拿快递" and lines[1].endswith("（每周） 交周报")
    assert "没有找到" in cancel.invoke({"reminder_id": "abcdef"}, config=cfg("u1"))
    assert cancel.invoke({"reminder_id": sid}, config=cfg("u1")) == f"已取消提醒 {sid}。"
    assert len(listing.invoke({}, config=cfg("u1")).splitlines()) == 1


async def test_custom_reminder_fires_and_repeats():
    store, sent = ReminderStore(), []
    s = Scheduler(store, campus_of=lambda u: FakeCampus(), user_ids=lambda: [], push=None)

    async def push(uid, text):
        sent.append(text)
        return "sent"
    s.push = push
    first = bj_at(date(2026, 12, 4), 7, 50)  # 周五
    store.add("u1", "custom", custom_planned({"series": "a1b2c3", "text": "交周报", "repeat": "weekdays"}, first), WED_20)
    assert (await s.fire(first + 30))["fired"] == 1
    assert sent == ["爱小荔提醒：交周报"]
    assert [fmt_when(d["fire_at"]) for d in store.custom_active("u1")] == ["12月7日 星期一 07:50"]
    # 错过补发期（停机）：这次作废，但下一次照排
    nxt = store.custom_active("u1")[0]["fire_at"]
    assert (await s.fire(nxt + CUSTOM_GRACE + 60))["expired"] == 1
    assert [fmt_when(d["fire_at"]) for d in store.custom_active("u1")] == ["12月8日 星期二 07:50"]
    assert len(sent) == 1
    assert store.inbox("u1", first + 60)["items"][0]["text"] == "交周报"


def test_model_creates_reminder_through_graph(home):
    """经过真实的对话图：模型调用 reminder_create，提醒记在当前用户名下，工具结果回到模型。"""
    import json as _json

    from langchain_core.messages import AIMessage

    from szu_agent.web.app import create_app

    from .conftest import ai_tool_call

    llm = ScriptedChatModel(script=[ai_tool_call("reminder_create", {"text": "拿快递", "after_minutes": 30}),
                                    AIMessage(content="好的，30 分钟后提醒你")])
    with TestClient(create_app(mock=True, llm=llm)) as client:
        with client.stream("POST", "/api/chat", json={"thread_id": "t1", "message": "半小时后提醒我拿快递"}) as resp:
            events = [_json.loads(line[5:]) for line in resp.iter_lines() if line.startswith("data:")]
    assert any(e.get("type") == "tool_end" and e.get("name") == "reminder_create" for e in events)
    assert [d["text"] for d in ReminderStore().custom_active(users.LOCAL)] == ["拿快递"]


def test_reminder_page_cancel_and_toggle(home):
    """“记忆”页的提醒列表：逐条取消（重复的连同以后的）；借书提醒开关关了再开能恢复，但单独取消过的那条不回来。"""
    from szu_agent.web.app import create_app

    store = ReminderStore()
    now = datetime.now(CST).timestamp()
    due = datetime.fromtimestamp(now + 10 * 86400, CST).date().isoformat()
    data = loans(("三体", due))
    store.save_snapshot(users.LOCAL, "loans", data, now)
    store.sync(users.LOCAL, "loan_due", plan_loan_reminders(data), now)
    store.add(users.LOCAL, "custom", custom_planned({"series": "a1b2c3", "text": "交周报", "repeat": "weekly"}, now + 3600), now)

    with TestClient(create_app(mock=True, llm=ScriptedChatModel(script=[]))) as client:
        up = client.get("/api/reminders?upcoming=100").json()["upcoming"]
        assert len(up) == 4 and up[0]["text"] == "交周报" and up[1]["text"].startswith("《三体》3 天后")
        assert up[0]["repeat"] == "weekly" and "星期" in up[0]["when"]
        assert client.delete(f"/api/reminders/{up[0]['id']}").json()["ok"]
        assert store.custom_active(users.LOCAL) == []                     # 重复提醒整个系列都取消了
        assert client.delete(f"/api/reminders/{up[1]['id']}").json()["ok"]  # 单独取消“前 3 天”那条
        assert client.delete(f"/api/reminders/{up[1]['id']}").status_code == 404

        client.put("/api/reminders/settings", json={"loanDue": False})
        assert client.get("/api/reminders?upcoming=100").json()["upcoming"] == []
        client.put("/api/reminders/settings", json={"loanDue": True})
        back = client.get("/api/reminders?upcoming=100").json()["upcoming"]
        assert len(back) == 2 and all("3 天后" not in u["text"] for u in back)  # 恢复了，但单独取消的那条没回来
