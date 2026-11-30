"""主动推送实验（channels/probe.py）：发哪几种消息、令牌和用户 id 不外泄、固定令牌跨次保留、结果文件 600。"""

from __future__ import annotations

import json
import os
import stat
import sys

import httpx
import pytest

from szu_agent import users
from szu_agent.channels.ilink import Account, AccountStore, write_private
from szu_agent.channels.probe import bound_users, fingerprint, run_probe

OWNER = "owner-secret@im.wechat"
NOW = 1_800_000_000.0


def bind(user_id: str = users.LOCAL, ctx: str | None = "ctx-old", last: float | None = NOW - 7200) -> None:
    AccountStore(user_id).save(Account(bot_token="tok-secret", bot_id="bot", owner_id=OWNER, base_url="https://ilink.test"))
    peers = {OWNER: {"ctx": ctx, "last": last}} if ctx else {}
    write_private(users.wechat_dir(user_id) / "state.json", {"buf": "", "peers": peers})


def recorder(responses: list[dict] | None = None):
    sent: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        sent.append(json.loads(req.content)["msg"])
        body = (responses or [{"ret": 0}])[min(len(sent) - 1, len(responses or [1]) - 1)]
        return httpx.Response(200, json=body)

    return sent, httpx.MockTransport(handler)


async def test_first_run_sends_latest_and_tokenless():
    bind()
    sent, transport = recorder()
    lines: list[str] = []
    run = await run_probe(users.LOCAL, out=lines.append, now=NOW, transport=transport)
    assert [m.get("context_token") for m in sent] == ["ctx-old", None]  # 固定令牌和最新相同，不重复发
    assert all(m["to_user_id"] == OWNER for m in sent)
    assert "#1A" in sent[0]["item_list"][0]["text_item"]["text"] and "约 2 小时前" in sent[0]["item_list"][0]["text_item"]["text"]
    assert [r["key"] for r in run["results"]] == ["1A", "1C"] and all(r["accepted"] for r in run["results"])
    out = "\n".join(lines)
    for secret in ("ctx-old", "tok-secret", OWNER):
        assert secret not in out
    assert fingerprint("ctx-old") in out
    saved = (users.wechat_dir(users.LOCAL) / "probe.json").read_text(encoding="utf-8")
    assert "owner-secret" not in saved and "tok-secret" not in saved
    if sys.platform != "win32":
        assert stat.S_IMODE(os.stat(users.wechat_dir(users.LOCAL) / "probe.json").st_mode) == 0o600


async def test_pinned_token_survives_new_messages_and_records_rejections():
    bind()
    await run_probe(users.LOCAL, out=lambda _: None, now=NOW, transport=recorder()[1])
    bind(ctx="ctx-new", last=NOW + 3000)  # 之后用户照常聊天，最新令牌变了
    sent, transport = recorder([{"ret": 0}, {"ret": -2, "errmsg": "context expired"}, {"ret": 0}])
    lines: list[str] = []
    run = await run_probe(users.LOCAL, out=lines.append, now=NOW + 86400, transport=transport)
    assert [m.get("context_token") for m in sent] == ["ctx-new", "ctx-old", None]
    b = run["results"][1]
    assert b["key"] == "2B" and b["ageHours"] == 26.0 and not b["accepted"] and b["errmsg"] == "context expired"
    out = "\n".join(lines)
    assert "1A" in out and "2B" in out and "context expired" in out  # 表里有历次结果

    await run_probe(users.LOCAL, repin=True, out=lambda _: None, now=NOW + 90000, transport=recorder()[1])
    probe = json.loads((users.wechat_dir(users.LOCAL) / "probe.json").read_text(encoding="utf-8"))
    assert probe["pinned"]["ctx"] == "ctx-new"


async def test_no_state_sends_only_tokenless_and_http_errors_are_recorded():
    bind(ctx=None)
    transport = httpx.MockTransport(lambda req: httpx.Response(500))
    lines: list[str] = []
    run = await run_probe(users.LOCAL, out=lines.append, now=NOW, transport=transport)
    assert [(r["key"], r["accepted"], r.get("http")) for r in run["results"]] == [("1C", False, 500)]
    assert any("没有令牌" in ln for ln in lines)


def test_bound_users_finds_single_and_multiuser_bindings():
    assert bound_users() == []
    uid = "a" * 32
    bind(uid)
    assert bound_users() == [uid]
    bind()
    assert bound_users() == [users.LOCAL, uid]
