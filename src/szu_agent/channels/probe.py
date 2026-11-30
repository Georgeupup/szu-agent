"""实验：微信 bot 能不能“主动”发消息（不是在回复刚收到的那条）——定时提醒选渠道之前要先弄清楚。

协议文档（Tencent/openclaw-weixin docs/protocol_zh_CN.md，2026-11-29 复读）只说“回复对应会话时回传入站消息中的
context_token”，没写令牌多久过期、能不能反复用、不带令牌服务端收不收（“需要另行验证”）。所以做实验：

    szu-agent wechat probe      # 每次运行发最多三条带编号的测试消息，结果记在 wechat/probe.json

  A 最新令牌  state.json 里最近一条入站消息的 context_token（真正做提醒时会用它）
  B 固定令牌  第一次运行时复制下来的那个旧令牌（之后照常聊天也不影响它变老；和 A 相同时不发）
  C 不带令牌  完全主动推送

间隔 1 小时、1 天、3 天各跑一次。**接口返回成功不等于手机收到**，以手机上实际出现的编号为准。
令牌和微信用户 id 不打印、不写进结果；只给令牌指纹（sha256 前 8 位），用来看令牌是不是每条消息都换。
"""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Any, Callable

import httpx

from .. import users
from .ilink import AccountStore, IlinkClient, IlinkError, write_private

PROBE_FILE = "probe.json"


def fingerprint(token: str | None) -> str | None:
    return hashlib.sha256(token.encode()).hexdigest()[:8] if token else None


def bound_users() -> list[str]:
    """本机上绑定了微信的用户：单人模式是 local，多人服务器是 users/<id>（不管当前 shell 有没有开多人模式开关）。"""
    found = [users.LOCAL] if (users.user_dir(users.LOCAL) / "wechat" / "account.json").exists() else []
    root = users.user_dir(users.LOCAL) / "users"
    found += sorted(p.parent.parent.name for p in root.glob("*/wechat/account.json")
                    if users.valid_user_id(p.parent.parent.name) and p.parent.parent.name != users.LOCAL)
    return found


def _hours(since: float | None, now: float) -> float | None:
    return round((now - since) / 3600, 1) if since else None


def _fmt_age(h: float | None) -> str:
    return "时间未知" if h is None else f"约 {h:g} 小时前收到"


async def run_probe(user_id: str, *, repin: bool = False, out: Callable[[str], None] = print,
                    now: float | None = None, transport: httpx.AsyncBaseTransport | None = None) -> dict[str, Any]:
    now = time.time() if now is None else now
    account = AccountStore(user_id).load()
    if account is None:
        raise IlinkError("NOT_BOUND", "这个用户还没绑定微信")
    wdir = users.wechat_dir(user_id)
    try:  # 只读服务的状态文件，不写回（服务可能正在运行）
        state = json.loads((wdir / "state.json").read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        state = {}
    peer = (state.get("peers") or {}).get(account.owner_id) or {}
    latest, last = peer.get("ctx"), peer.get("last")

    path = wdir / PROBE_FILE
    try:
        probe = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, ValueError):
        probe = {}
    probe.setdefault("runs", [])
    if latest and (repin or not probe.get("pinned")):
        probe["pinned"] = {"ctx": latest, "since": last, "pinnedAt": now}
    pinned = probe.get("pinned") or {}

    variants: list[tuple[str, str, str | None, float | None]] = []
    if latest:
        variants.append(("A", "最新令牌", latest, last))
    if pinned.get("ctx") and pinned["ctx"] != latest:
        variants.append(("B", "固定的旧令牌", pinned["ctx"], pinned.get("since")))
    variants.append(("C", "不带令牌", None, None))

    n = len(probe["runs"]) + 1
    run: dict[str, Any] = {"n": n, "at": time.strftime("%Y-%m-%d %H:%M", time.localtime(now)), "results": []}
    client = IlinkClient(account.bot_token, account.base_url, transport=transport)
    try:
        for key, label, token, since in variants:
            age = _hours(since, now)
            text = (f"【爱小荔 · 主动推送测试 #{n}{key}】{label}（{_fmt_age(age) if token else '完全主动'}）。"
                    "收到了请记下编号，不用回复。")
            r: dict[str, Any] = {"key": f"{n}{key}", "variant": label, "fp": fingerprint(token), "ageHours": age}
            try:
                data = await client.send_raw(account.owner_id, text, token)
                r.update({k: data[k] for k in ("ret", "errcode", "errmsg") if k in data})
                r["keys"] = sorted(data)  # 响应里有哪些字段（不含值），万一失败信息藏在别的字段里
                r["accepted"] = data.get("ret") in (None, 0) and data.get("errcode") in (None, 0)
            except httpx.HTTPStatusError as exc:
                r.update(accepted=False, http=exc.response.status_code)
            except httpx.HTTPError as exc:
                r.update(accepted=False, error=type(exc).__name__)
            run["results"].append(r)
    finally:
        await client.aclose()

    probe["runs"].append(run)
    path.parent.mkdir(parents=True, exist_ok=True)
    write_private(path, probe)

    out(f"第 {n} 次测试（{run['at']}）。令牌指纹：最新 {fingerprint(latest) or '无'}，固定 {fingerprint(pinned.get('ctx')) or '无'}")
    if not latest:
        out("state.json 里没有令牌：先在微信里给爱小荔发一条消息（服务要在运行），再跑这个命令。")
    out("编号  时间              方式          令牌指纹  令牌年龄  接口结果")
    for p in probe["runs"]:
        for r in p["results"]:
            res = "接受" if r.get("accepted") else "拒绝"
            detail = ", ".join(f"{k}={r[k]}" for k in ("ret", "errcode", "errmsg", "http", "error") if r.get(k) not in (None, ""))
            age = "—" if r.get("ageHours") is None else f"{r['ageHours']:g}h"
            out(f"{r['key']:<5} {p['at']}  {r['variant']:<10}  {r.get('fp') or '—':<8}  {age:>7}  "
                f"{res}{'（' + detail + '）' if detail else ''}")
    out("接口“接受”不等于送达：请对照手机微信里实际收到了哪些编号，把这张表和收到的编号一起贴回来。")
    return run
