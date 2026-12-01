"""用户自定义提醒的工具：reminder_create / reminder_list / reminder_cancel（2026-12-01）。

和 remember_user_info 一样是 agent 本地工具（不访问学校系统，不放进 MCP）：
  - 提醒记到谁名下由服务器决定（config 里的 user_id，由 LangChain 注入，不是工具参数），模型改不了
  - 模型只填结构化字段：哪天（今天/明天/周三/下周一/日期）、几点（HH:MM）、或几分钟后，以及重复方式；
    具体时间由 reminders.resolve_when 用代码算好，工具返回算出来的时间，模型照着复述，让用户核对
  - 创建、取消都不弹确认卡片：动的只是用户自己的提醒，说错了随时能取消；学校系统的写操作才走 preview + confirm
发送和借书到期提醒走同一个调度循环（reminders.Scheduler）。
"""

from __future__ import annotations

import secrets
import time as _time
from typing import Annotated, Literal

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool
from pydantic import Field

from ..reminders import CUSTOM_MAX_ACTIVE, REPEATS, ReminderStore, custom_planned, fmt_when, push_window, resolve_when
from ..users import user_of

WHERE = "到时会显示在网页首页；如果用户在那之前 {h} 小时内在微信里和你说过话，也会发到微信"


def make_reminder_tools(store: ReminderStore | None = None):
    store = store or ReminderStore()

    @tool
    def reminder_create(
        text: Annotated[str, Field(min_length=1, max_length=60, description="到时提醒什么，简短，如“去菜鸟驿站拿快递”")],
        config: RunnableConfig,
        time: Annotated[str | None, Field(description="几点，24 小时制 HH:MM，如晚上八点半写 20:30；用了 after_minutes 就不填")] = None,
        day: Annotated[str | None, Field(description="哪天：今天/明天/后天/大后天、周一…周日、下周一…下周日，或 YYYY-MM-DD。"
                                                     "照用户的原话填，不要自己换算成日期；用户没说哪天就不填")] = None,
        after_minutes: Annotated[int | None, Field(ge=1, description="“半小时后”“两个小时后”这类：从现在起多少分钟")] = None,
        repeat: Annotated[Literal["none", "daily", "weekdays", "weekly"],
                          Field(description="重复：none 不重复，daily 每天，weekdays 周一到周五，weekly 每周同一天")] = "none",
    ) -> str:
        """给用户设一个定时提醒（“明早 8 点提醒我拿快递”“每周一 7:50 提醒我交周报”“半小时后叫我”）。
        时间由工具按北京时间算好，回复时照抄返回的时间让用户核对，不要自己推算。
        借书到期不需要设，系统会自动提醒。"""
        uid = user_of(config)
        now = _time.time()
        if repeat != "none" and after_minutes is not None:
            return "重复提醒要给具体几点（time），不能用 after_minutes。"
        try:
            fire = resolve_when(now, day=day, time=time, after_minutes=after_minutes)
        except ValueError as exc:
            return f"没有设上：{exc}"
        if len(store.custom_active(uid)) >= CUSTOM_MAX_ACTIVE:
            return f"没有设上：已经有 {CUSTOM_MAX_ACTIVE} 条还没到的提醒了，先用 reminder_list 看看、取消几条不需要的。"
        series = secrets.token_hex(3)
        data = {"series": series, "text": text.strip(), "repeat": repeat}
        store.add(uid, "custom", custom_planned(data, fire), now)
        again = "" if repeat == "none" else f"，之后{REPEATS[repeat]}这个时间提醒"
        return (f"已设好提醒（编号 {series}）：{fmt_when(fire)}{again}，内容“{data['text']}”。"
                f"{WHERE.format(h=round(push_window() / 3600))}。")

    @tool
    def reminder_list(config: RunnableConfig) -> str:
        """列出用户设的、还没到的提醒（编号、下次时间、内容、重复方式）。取消前先用它找编号。"""
        items = store.custom_active(user_of(config))
        if not items:
            return "没有还没到的自定义提醒。（借书到期是自动提醒，不在这里。）"
        return "\n".join(f"{d['series']}：{fmt_when(d['fire_at'])}"
                         f"{'' if d.get('repeat', 'none') == 'none' else '（' + REPEATS[d['repeat']] + '）'} {d['text']}"
                         for d in items)

    @tool
    def reminder_cancel(
        reminder_id: Annotated[str, Field(pattern=r"^[0-9a-f]{6}$", description="提醒编号（reminder_list 或创建时返回的 6 位编号）")],
        config: RunnableConfig,
    ) -> str:
        """取消用户设的一个提醒；重复的提醒会把以后的都取消。"""
        n = store.cancel_series(user_of(config), reminder_id)
        return f"已取消提醒 {reminder_id}。" if n else f"没有找到还没到的提醒 {reminder_id}（可能已经发过或已取消），可以用 reminder_list 看看。"

    return [reminder_create, reminder_list, reminder_cancel]

