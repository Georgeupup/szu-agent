"""定时提醒：到点主动告诉用户的事。规则提醒：借书到期（2026-12-01）；用户自定义提醒（agent/reminder_tools.py，2026-12-01）。

组成
  ReminderStore        SQLite（~/.szu-agent/reminders.sqlite，600）：提醒、借阅快照、每人设置。每行都带 user_id。
  plan_loan_reminders  纯函数：借阅快照 → 到期前 3 天 / 前 1 天 / 当天 9:00（北京时间）的提醒。不经过模型。
  Scheduler            Web 进程里的后台循环（lifespan 启动）：每天 8 点后给每个用户读一次借阅、重排提醒，到点发送。

设计取舍
  - 提醒存库，不放内存定时器：服务重启后接着扫，不会丢。
  - 去重键 (user_id, key)，key 里带应还日期：同一次到期只提醒一次。续借后应还日期变了 → 旧的待发提醒取消，按新日期重排；
    书还了 → 取消。
  - 发送“先占后发”：UPDATE … WHERE status='pending' 抢到了才发。重启、补跑、将来多进程都不会重复发（宁可漏一次也不重复）。
  - 时间一律按北京时间（固定 UTC+8）：首尔服务器是 UTC+9，Windows 上 zoneinfo 还要额外装 tzdata，所以不用系统时区。
  - 学校登录过期时读不到借阅：照上次的快照提醒，并注明“按 X 月 X 日的记录”。不为后台任务保存密码。
  - 服务停机错过了发送时间：12 小时内补发，再晚就作废（过时的“明天到期”比不发更糟）。
  - 自定义提醒：模型只填结构化字段（哪天 / 几点 / 几分钟后 / 重复方式），具体时间由 resolve_when 用代码算，
    不让模型做日期运算（和校历工具同一个思路）。重复的提醒每次发出后再排下一次（从计划时间往后推，不随发送延迟漂移）。
  - 渠道：网页首页的提醒列表一定有；微信只在用户最近 N 小时内给 bot 发过消息时推。
    2026-11-30 实测：接口返回成功不等于送达，能否送达取决于距用户最后一条消息多久（已证实 ≥7.8 小时）。
    SZU_AGENT_WECHAT_PUSH_HOURS 默认 24，等 48 小时实测后再定。
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable

from .campus import CampusError
from .campus.session import agent_home

log = logging.getLogger(__name__)

CST = timezone(timedelta(hours=8))

LOAN_OFFSETS = (3, 1, 0)   # 到期前几天提醒
FIRE_HOUR = 9              # 北京时间几点发
FIRE_GRACE = 12 * 3600     # 借书提醒错过发送时间后多久内还补发
CUSTOM_GRACE = 2 * 3600    # 自定义提醒：“8 点提醒我拿快递”到中午才发就没意义了
CUSTOM_MAX_ACTIVE = 20     # 每人最多这么多条还没发的自定义提醒
CUSTOM_MAX_DAYS = 366
REFRESH_HOUR = 8           # 每天几点后刷新借阅；按用户错开 0-59 分钟，不在同一时刻集中访问图书馆
TICK_SECONDS = 60          # 自定义提醒要准点，每分钟扫一次（每次只是几条 SQLite 查询）
FIRST_TICK_DELAY = 60      # 服务刚启动先不扫（测试里的短命服务不会碰到）
INBOX_DAYS = 7

SETTINGS = {"loanDue": True}  # 每人可关；默认开

SCHEMA = """
CREATE TABLE IF NOT EXISTS reminders (
    id INTEGER PRIMARY KEY,
    user_id TEXT NOT NULL,
    kind TEXT NOT NULL,            -- loan_due
    key TEXT NOT NULL,             -- 去重键（同一用户内唯一）
    fire_at REAL NOT NULL,         -- 什么时候发（Unix 秒）
    expire_at REAL NOT NULL,       -- 过了这个时间还没发就作废
    data TEXT NOT NULL,            -- 渲染文字用的参数（JSON）
    status TEXT NOT NULL DEFAULT 'pending',   -- pending / fired / cancelled（用户取消、书还了、续借了）/ disabled（整类关掉）/ expired
    body TEXT,                     -- 发出去的文字（发送时生成）
    channels TEXT,                 -- 各渠道结果（JSON）：{"web": true, "wechat": "sent" / "outside_window" / ...}
    created_at REAL NOT NULL,
    fired_at REAL,
    read_at REAL,
    UNIQUE (user_id, key)
);
CREATE INDEX IF NOT EXISTS reminders_due ON reminders (status, fire_at);
CREATE TABLE IF NOT EXISTS snapshots (
    user_id TEXT NOT NULL,
    name TEXT NOT NULL,            -- loans
    data TEXT,                     -- 最近一次成功读到的结果（JSON）
    fetched_at REAL,               -- 最近一次成功的时间
    tried_at REAL NOT NULL,        -- 最近一次尝试的时间（成功或失败）
    error TEXT,                    -- 最近一次失败的错误码；成功时清空
    PRIMARY KEY (user_id, name)
);
CREATE TABLE IF NOT EXISTS settings (
    user_id TEXT NOT NULL,
    name TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (user_id, name)
);
"""


def bj(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, CST)


def bj_at(day: date, hour: int, minute: int = 0) -> float:
    return datetime(day.year, day.month, day.day, hour, minute, tzinfo=CST).timestamp()


def md(d: date) -> str:
    return f"{d.month}月{d.day}日"


WEEKDAYS = "一二三四五六日"


def fmt_when(ts: float) -> str:
    t = bj(ts)
    return f"{md(t.date())} 星期{WEEKDAYS[t.weekday()]} {t:%H:%M}"


# ------------------------------ 自定义提醒：时间由代码算 ------------------------------ #

REPEATS = {"none": "不重复", "daily": "每天", "weekdays": "每个工作日（周一到周五）", "weekly": "每周"}
_WD = {c: i for i, c in enumerate(WEEKDAYS)} | {"天": 6}


def resolve_when(now: float, *, day: str | None = None, time: str | None = None, after_minutes: int | None = None) -> float:
    """把模型给的结构化字段换成具体时间（北京时间）。参数不对时抛 ValueError，消息直接给模型看。

    after_minutes：“半小时后”这类，从现在算。
    time：24 小时制 HH:MM。day 不填 = 今天这个时间还没到就今天，过了就明天。
    day：今天 / 明天 / 后天 / 大后天；周一…周日（最近的那一个，今天是周三且时间未到就是今天）；
         下周一…下周日（下一个自然周，周一开始）；或 YYYY-MM-DD。"""
    if after_minutes is not None:
        if not 1 <= after_minutes <= CUSTOM_MAX_DAYS * 1440:
            raise ValueError("after_minutes 要在 1 分钟到一年之间")
        return now + after_minutes * 60
    hm = re.fullmatch(r"([01]?\d|2[0-3])[:：]([0-5]\d)", (time or "").strip())
    if not hm:
        raise ValueError("time 要写成 24 小时制 HH:MM，比如晚上八点半是 20:30")
    hour, minute = int(hm.group(1)), int(hm.group(2))
    today = bj(now).date()
    d = (day or "").strip()
    if not d:
        ts = bj_at(today, hour, minute)
        return ts if ts > now else bj_at(today + timedelta(days=1), hour, minute)
    rel = {"今天": 0, "明天": 1, "后天": 2, "大后天": 3}
    if d in rel:
        target = today + timedelta(days=rel[d])
    elif wm := re.fullmatch(r"(下)?(?:周|星期|礼拜)([一二三四五六日天])", d):
        wd = _WD[wm.group(2)]
        if wm.group(1):
            target = today + timedelta(days=7 - today.weekday() + wd)
        else:
            target = today + timedelta(days=(wd - today.weekday()) % 7)
            if bj_at(target, hour, minute) <= now:
                target += timedelta(days=7)
    elif re.fullmatch(r"\d{4}-\d{2}-\d{2}", d):
        target = date.fromisoformat(d)
    else:
        raise ValueError("day 只能是 今天/明天/后天/大后天、周一…周日、下周一…下周日，或 YYYY-MM-DD")
    ts = bj_at(target, hour, minute)
    if ts <= now:
        raise ValueError(f"{fmt_when(ts)} 已经过去了")
    if ts - now > CUSTOM_MAX_DAYS * 86400:
        raise ValueError("最多只能设一年以内的提醒")
    return ts


def next_occurrence(prev: float, repeat: str, now: float) -> float | None:
    """重复提醒的下一次：从上一次的计划时间往后推（不是从实际发送时间），推到 now 之后为止。"""
    if repeat not in ("daily", "weekdays", "weekly"):
        return None
    t = prev
    while True:
        t += 7 * 86400 if repeat == "weekly" else 86400  # 固定 UTC+8，没有夏令时，按秒加就是按天加
        if repeat == "weekdays" and bj(t).weekday() >= 5:
            continue
        if t > now:
            return t


# ------------------------------ 规则：借书到期 ------------------------------ #

@dataclass
class Planned:
    key: str
    fire_at: float
    expire_at: float
    data: dict[str, Any] = field(default_factory=dict)


def plan_loan_reminders(loans: dict[str, Any]) -> list[Planned]:
    """正借着的每本书：到期前 3 天、前 1 天、当天 9:00 各一条。已经逾期的不在这里提醒（以后单独做）。
    图书馆的借书历史不给登录号（解析层也不取），一次借阅用“书目号 + 借期”认。"""
    out = []
    for r in loans.get("current") or []:
        try:
            due = date.fromisoformat(r.get("dueDate") or "")
        except ValueError:
            continue
        book = r.get("ctrlno") or r.get("title") or "?"
        for offset in LOAN_OFFSETS:
            fire = bj_at(due - timedelta(days=offset), FIRE_HOUR)
            out.append(Planned(key=f"loan:{book}:{r.get('borrowedAt')}:{due.isoformat()}:{offset}",
                               fire_at=fire, expire_at=fire + FIRE_GRACE,
                               data={"title": r.get("title") or "借的书", "dueDate": due.isoformat(), "offset": offset}))
    return out


def custom_planned(data: dict[str, Any], fire_at: float) -> Planned:
    """自定义提醒的一次发送。key 带系列号和时间：同一系列同一时刻只有一条（重复排下一次时也不会重复插入）。"""
    return Planned(key=f"custom:{data['series']}:{int(fire_at)}", fire_at=fire_at, expire_at=fire_at + CUSTOM_GRACE, data=data)


def render_loan(data: dict[str, Any]) -> str:
    due = date.fromisoformat(data["dueDate"])
    when = {0: "今天到期", 1: f"明天（{md(due)}）到期"}.get(data["offset"], f"{data['offset']} 天后（{md(due)}）到期")
    return f"《{data['title']}》{when}"


def staleness_note(snap: dict[str, Any] | None, now: float) -> str | None:
    """借阅不是今天读到的（学校登录过期等）：注明按哪天的记录。"""
    if not snap or not snap.get("fetched_at") or bj(snap["fetched_at"]).date() == bj(now).date():
        return None
    note = f"（按 {md(bj(snap['fetched_at']).date())} 查到的记录"
    if snap.get("error") in ("LOGIN_REQUIRED", "MFA_REQUIRED"):
        return note + "。学校登录已过期，续借前需要先在网页上重新登录）"
    return note + "，今天没能刷新）"


def compose_custom(texts: list[str]) -> str:
    return "爱小荔提醒：" + texts[0] if len(texts) == 1 else "\n".join(["爱小荔提醒：", *(f"· {t}" for t in texts)])


def compose(lines: list[str], note: str | None) -> str:
    head = "爱小荔提醒：借的书快到期了" if len(lines) > 1 else "爱小荔提醒"
    body = "\n".join([head, *lines])
    if note:
        body += "\n" + note
    return body + "\n要续借可以直接回复「续借」。"


# ------------------------------ 存储 ------------------------------ #

class ReminderStore:
    def __init__(self, path: Path | None = None) -> None:
        self.path = path or agent_home() / "reminders.sqlite"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._connect() as db:
            db.executescript(SCHEMA)
        try:
            self.path.chmod(0o600)
        except OSError:
            pass

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        return db

    # ---- 提醒 ----

    def sync(self, user_id: str, kind: str, planned: list[Planned], now: float) -> dict[str, int]:
        """把这个用户某类提醒同步成 planned：新的插入（已存在的不动），不在 planned 里的待发提醒取消。
        已经过了补发期的不插入（例如刚开始用时，这本书的“前 3 天”早就过了）。"""
        keys = [p.key for p in planned]
        added = 0
        with self._lock, self._connect() as db:
            for p in planned:
                if p.expire_at <= now:
                    continue
                cur = db.execute(
                    "INSERT OR IGNORE INTO reminders (user_id, kind, key, fire_at, expire_at, data, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (user_id, kind, p.key, p.fire_at, p.expire_at, json.dumps(p.data, ensure_ascii=False), now))
                added += cur.rowcount
            marks = ",".join("?" * len(keys))
            cur = db.execute(
                f"UPDATE reminders SET status = 'cancelled' WHERE user_id = ? AND kind = ? AND status = 'pending'"
                + (f" AND key NOT IN ({marks})" if keys else ""), (user_id, kind, *keys))
            return {"added": added, "cancelled": cur.rowcount}

    def add(self, user_id: str, kind: str, p: Planned, now: float) -> bool:
        with self._lock, self._connect() as db:
            return db.execute(
                "INSERT OR IGNORE INTO reminders (user_id, kind, key, fire_at, expire_at, data, created_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (user_id, kind, p.key, p.fire_at, p.expire_at, json.dumps(p.data, ensure_ascii=False), now)).rowcount == 1

    def custom_active(self, user_id: str) -> list[dict[str, Any]]:
        """这个人还没发的自定义提醒（重复的提醒同一时刻只有下一次是 pending）。"""
        with self._connect() as db:
            rows = db.execute("SELECT fire_at, data FROM reminders WHERE user_id = ? AND kind = 'custom' AND status = 'pending'"
                              " ORDER BY fire_at", (user_id,)).fetchall()
        return [{**json.loads(r["data"]), "fire_at": r["fire_at"]} for r in rows]

    def cancel_series(self, user_id: str, series: str) -> int:
        if not re.fullmatch(r"[0-9a-f]{6}", series):
            return 0
        with self._lock, self._connect() as db:
            return db.execute("UPDATE reminders SET status = 'cancelled' WHERE user_id = ? AND kind = 'custom'"
                              " AND status = 'pending' AND key LIKE ?", (user_id, f"custom:{series}:%")).rowcount

    def disable_kind(self, user_id: str, kind: str) -> int:
        """关掉一整类（借书提醒开关）：标成 disabled 而不是 cancelled，重新打开时能恢复；用户单独取消的那几条仍是 cancelled。"""
        with self._lock, self._connect() as db:
            return db.execute("UPDATE reminders SET status = 'disabled' WHERE user_id = ? AND kind = ? AND status = 'pending'",
                              (user_id, kind)).rowcount

    def enable_kind(self, user_id: str, kind: str, now: float) -> int:
        with self._lock, self._connect() as db:
            return db.execute("UPDATE reminders SET status = 'pending' WHERE user_id = ? AND kind = ? AND status = 'disabled'"
                              " AND expire_at > ?", (user_id, kind, now)).rowcount

    def cancel(self, user_id: str, rid: int) -> int:
        """网页上点“取消”：只能取消自己的、还没发的。自定义的重复提醒连同以后的一起取消；
        借书提醒只取消这一条（早上重排时 INSERT OR IGNORE 不会把它加回来）。"""
        with self._connect() as db:
            r = db.execute("SELECT kind, data FROM reminders WHERE id = ? AND user_id = ? AND status = 'pending'",
                           (rid, user_id)).fetchone()
        if r is None:
            return 0
        if r["kind"] == "custom":
            return self.cancel_series(user_id, json.loads(r["data"]).get("series", ""))
        with self._lock, self._connect() as db:
            return db.execute("UPDATE reminders SET status = 'cancelled' WHERE id = ? AND user_id = ? AND status = 'pending'",
                              (rid, user_id)).rowcount

    def due(self, now: float) -> list[dict[str, Any]]:
        with self._connect() as db:
            rows = db.execute("SELECT * FROM reminders WHERE status = 'pending' AND fire_at <= ? ORDER BY fire_at, id",
                              (now,)).fetchall()
        return [dict(r) for r in rows]

    def claim(self, rid: int, now: float) -> bool:
        """先占后发：只有把 pending 改成 fired 的那一次调用能发（最多一次）。"""
        with self._lock, self._connect() as db:
            return db.execute("UPDATE reminders SET status = 'fired', fired_at = ? WHERE id = ? AND status = 'pending'",
                              (now, rid)).rowcount == 1

    def expire(self, rid: int) -> None:
        with self._lock, self._connect() as db:
            db.execute("UPDATE reminders SET status = 'expired' WHERE id = ? AND status = 'pending'", (rid,))

    def delivered(self, rid: int, body: str, channels: dict[str, Any]) -> None:
        with self._lock, self._connect() as db:
            db.execute("UPDATE reminders SET body = ?, channels = ? WHERE id = ?",
                       (body, json.dumps(channels, ensure_ascii=False), rid))

    def inbox(self, user_id: str, now: float, *, upcoming: int = 5) -> dict[str, Any]:
        since = now - INBOX_DAYS * 86400
        with self._connect() as db:
            fired = db.execute(
                "SELECT id, kind, data, body, fired_at, read_at FROM reminders WHERE user_id = ? AND status = 'fired'"
                " AND fired_at >= ? ORDER BY read_at IS NOT NULL, fired_at DESC LIMIT 20", (user_id, since)).fetchall()
            pending = db.execute(
                "SELECT id, kind, data, fire_at FROM reminders WHERE user_id = ? AND status = 'pending'"
                " ORDER BY fire_at LIMIT ?", (user_id, upcoming)).fetchall()

        def item(r: sqlite3.Row) -> dict[str, Any]:
            d = json.loads(r["data"])
            out = {"id": r["id"], "kind": r["kind"], "title": d.get("title"), "dueDate": d.get("dueDate")}
            out["text"] = render_loan(d) if r["kind"] == "loan_due" else d.get("text", "")
            return out

        return {
            "items": [{**item(r), "firedAt": bj(r["fired_at"]).isoformat(timespec="minutes"), "read": r["read_at"] is not None}
                      for r in fired],
            "upcoming": [{**item(r), "fireAt": bj(r["fire_at"]).isoformat(timespec="minutes"), "when": fmt_when(r["fire_at"]),
                          "repeat": json.loads(r["data"]).get("repeat", "none")} for r in pending],
            "unread": sum(r["read_at"] is None for r in fired),
        }

    def mark_read(self, user_id: str, ids: list[int] | None, now: float) -> int:
        with self._lock, self._connect() as db:
            if ids is None:
                cur = db.execute("UPDATE reminders SET read_at = ? WHERE user_id = ? AND status = 'fired' AND read_at IS NULL",
                                 (now, user_id))
            else:
                marks = ",".join("?" * len(ids)) or "NULL"
                cur = db.execute(f"UPDATE reminders SET read_at = ? WHERE user_id = ? AND read_at IS NULL AND id IN ({marks})",
                                 (now, user_id, *ids))
            return cur.rowcount

    # ---- 快照 ----

    def snapshot(self, user_id: str, name: str) -> dict[str, Any] | None:
        with self._connect() as db:
            r = db.execute("SELECT * FROM snapshots WHERE user_id = ? AND name = ?", (user_id, name)).fetchone()
        if r is None:
            return None
        return {**dict(r), "data": json.loads(r["data"]) if r["data"] else None}

    def save_snapshot(self, user_id: str, name: str, data: Any, now: float) -> None:
        with self._lock, self._connect() as db:
            db.execute("INSERT INTO snapshots (user_id, name, data, fetched_at, tried_at, error) VALUES (?, ?, ?, ?, ?, NULL)"
                       " ON CONFLICT (user_id, name) DO UPDATE SET data = excluded.data, fetched_at = excluded.fetched_at,"
                       " tried_at = excluded.tried_at, error = NULL",
                       (user_id, name, json.dumps(data, ensure_ascii=False), now, now))

    def snapshot_failed(self, user_id: str, name: str, error: str, now: float) -> None:
        """读取失败：保留上次成功的数据，只记下这次尝试和错误码（今天不再重试）。"""
        with self._lock, self._connect() as db:
            db.execute("INSERT INTO snapshots (user_id, name, tried_at, error) VALUES (?, ?, ?, ?)"
                       " ON CONFLICT (user_id, name) DO UPDATE SET tried_at = excluded.tried_at, error = excluded.error",
                       (user_id, name, now, error))

    # ---- 设置 ----

    def settings(self, user_id: str) -> dict[str, Any]:
        with self._connect() as db:
            rows = db.execute("SELECT name, value FROM settings WHERE user_id = ?", (user_id,)).fetchall()
        saved = {r["name"]: json.loads(r["value"]) for r in rows}
        return {k: saved.get(k, v) for k, v in SETTINGS.items()}

    def set_setting(self, user_id: str, name: str, value: Any) -> None:
        if name not in SETTINGS:
            raise KeyError(name)
        with self._lock, self._connect() as db:
            db.execute("INSERT INTO settings (user_id, name, value) VALUES (?, ?, ?)"
                       " ON CONFLICT (user_id, name) DO UPDATE SET value = excluded.value",
                       (user_id, name, json.dumps(value)))

    def delete_user(self, user_id: str) -> None:
        with self._lock, self._connect() as db:
            for table in ("reminders", "snapshots", "settings"):
                db.execute(f"DELETE FROM {table} WHERE user_id = ?", (user_id,))


# ------------------------------ 调度 ------------------------------ #

def push_window() -> float:
    return float(os.environ.get("SZU_AGENT_WECHAT_PUSH_HOURS") or 24) * 3600


def refresh_offset(user_id: str) -> int:
    """每个用户固定错开 0-59 分钟（按 id 哈希）。"""
    return int(hashlib.sha256(user_id.encode()).hexdigest(), 16) % 3600


class Scheduler:
    """campus_of(user_id) 取这个人的学校客户端（Web 进程的 CampusPool）；user_ids() 列出有学校凭证的用户；
    push(user_id, text) 发微信，返回结果码（"sent" / "not_bound" / "outside_window" / "stale" / "error…"），没开微信时为 None。"""

    def __init__(self, store: ReminderStore, *, campus_of: Callable[[str], Any], user_ids: Callable[[], list[str]],
                 push: Callable[[str, str], Awaitable[str]] | None = None, clock: Callable[[], float] = time.time) -> None:
        self.store, self.campus_of, self.user_ids, self.push, self.clock = store, campus_of, user_ids, push, clock

    async def run(self) -> None:
        await asyncio.sleep(FIRST_TICK_DELAY)
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001  一轮出错不能让循环停掉
                log.exception("提醒调度出错")
            await asyncio.sleep(TICK_SECONDS)

    async def tick(self, now: float | None = None) -> dict[str, int]:
        now = self.clock() if now is None else now
        refreshed = 0
        for uid in self.user_ids():
            if self.store.settings(uid)["loanDue"] and self._refresh_due(uid, now):
                await self.refresh_loans(uid, now)
                refreshed += 1
        return {"refreshed": refreshed, **await self.fire(now)}

    def _refresh_due(self, user_id: str, now: float) -> bool:
        snap = self.store.snapshot(user_id, "loans")
        if snap is None:
            return True  # 第一次：马上读，好排上提醒
        today = bj(now).date()
        if bj(snap["tried_at"]).date() == today:
            return False  # 每天只试一次（失败也不重试：多半是登录过期，重试也没用）
        return now >= bj_at(today, REFRESH_HOUR) + refresh_offset(user_id)

    async def refresh_loans(self, user_id: str, now: float) -> None:
        try:
            data = await self.campus_of(user_id).library_my_loans()
        except CampusError as exc:
            self.store.snapshot_failed(user_id, "loans", exc.code, now)
            return
        except Exception as exc:  # noqa: BLE001  网络错误等：记下，明天再试
            log.warning("刷新借阅失败：%s", type(exc).__name__)
            self.store.snapshot_failed(user_id, "loans", type(exc).__name__, now)
            return
        self.store.save_snapshot(user_id, "loans", data, now)
        self.store.sync(user_id, "loan_due", plan_loan_reminders(data), now)

    async def fire(self, now: float) -> dict[str, int]:
        batches: dict[str, list[dict[str, Any]]] = {}
        expired = 0
        for r in self.store.due(now):
            if now > r["expire_at"]:
                self.store.expire(r["id"])
                expired += 1
                self._schedule_next(r, now)  # 重复提醒错过了这一次，下一次照排
            elif self.store.claim(r["id"], now):
                batches.setdefault((r["user_id"], r["kind"]), []).append(r)
                self._schedule_next(r, now)
        for (uid, kind), rows in batches.items():
            # 同一个人同一时刻到点的几条合成一条消息（借书和自定义提醒分开发）
            datas = [json.loads(r["data"]) for r in rows]
            if kind == "loan_due":
                lines = [render_loan(d) for d in datas]
                text = compose(lines, staleness_note(self.store.snapshot(uid, "loans"), now))
            else:
                lines = [d.get("text", "") for d in datas]
                text = compose_custom(lines)
            wechat = None
            if self.push is not None:
                try:
                    wechat = await self.push(uid, text)
                except Exception as exc:  # noqa: BLE001
                    wechat = f"error:{type(exc).__name__}"
            for r, line in zip(rows, lines):
                self.store.delivered(r["id"], line, {"web": True, "wechat": wechat})
        return {"fired": sum(map(len, batches.values())), "expired": expired}

    def _schedule_next(self, r: dict[str, Any], now: float) -> None:
        if r["kind"] != "custom":
            return
        d = json.loads(r["data"])
        nxt = next_occurrence(r["fire_at"], d.get("repeat", "none"), now)
        if nxt is not None:
            self.store.add(r["user_id"], "custom", custom_planned(d, nxt), now)
