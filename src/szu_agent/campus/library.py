"""图书馆预借登记的业务流程。真实模式和演示模式共用，只有“怎么取页面、怎么提交”不同（PrebookBackend）。

预借 = 馆员从书库把在架的书取出来，送到指定的取书点，读者收到通知后 3 天内去取。
和“我要预约”（书全部借出时排队）不是一回事，这里只做预借。

预借流程（和网页上一致）：
  1. 打开 addfb.aspx：拿到 ASP.NET 表单（隐藏字段）、取书点选项、预填的邮箱
  2. 预检 addfbcheckAjax.aspx：返回 0 才能继续；1=已预借过 2=没有可预借的册 3=无权限 4/5/6=数量已满 7=超时
     （网页在弹窗打开时自动调用这个预检，这里同样先查）
  3. 提交前读一次“我的预借”（myfb.aspx），记下这本书有几条记录
  4. 提交表单（模拟点击 Button1）
  5. 再读一次“我的预借”：这本书多出一条记录才算成功

成功与否以第 5 步为准。最初用的是“提交后再预检返回 1（已预借过）”，真实预借时（2026-11-14）
提交成功了、页面也提示“预借请求提交成功”，再预检却不是 1，被误报为“未确认”——所以改成核对记录列表，
它不依赖任何状态文字或返回码的含义。

取书地点：预览时可以不定（pickup=None），预览返回全部选项，由用户在确认卡片上点选；
图在人工确认节点把用户点的选项写进 confirm 调用（见 graph.human_review），提交时必须已经选定。

取消：myfb.aspx 里的 deletefb(fid, status)，只有 status==0 能取消；deletefbAjax.aspx?fid= 返回 1=操作成功、0=操作失败。
取消后同样再读一次列表，确认这条记录已经不能再取消。
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any, Protocol

from .contact import ContactStore, mask_email, mask_phone
from .errors import CampusError
from .parsers import (PREBOOK_CHECK, match_pickup, page_alerts, parse_loan_history, parse_my_prebooks, parse_prebook_form,
                      parse_renew_page)

EMAIL_RE = re.compile(r"^[\w.\-]+@([\w\-]+\.)+[A-Za-z]{2,4}$")  # 和页面 checkuemail() 一致
PREBOOK_RULES = [
    "收到“预借图书到书通知”后，3 天内到取书地点取书，否则视为违约",
    "违约三次将被取消预借资格 30 天",
]
MY_PREBOOK_URL = "https://www.lib.szu.edu.cn/opac/user/myfb.aspx"  # 我的图书馆 → 我的预借
MAX_LIST_PAGES = 3  # 找某条记录时最多翻几页（新记录在第一页）


class PrebookBackend(Protocol):
    async def prebook_form(self, ctrlno: str) -> tuple[str, str]: ...          # (html, 页面 URL)
    async def prebook_check(self, ctrlno: str, volume: str) -> str: ...        # 预检返回的数字
    async def prebook_submit(self, page_url: str, html: str, values: dict[str, str]) -> str: ...
    async def prebook_list_page(self, page: int) -> str: ...                    # myfb.aspx 的 HTML
    async def prebook_delete(self, fid: str) -> str: ...                        # deletefbAjax 的返回


def check_error(code: str) -> CampusError:
    if code in PREBOOK_CHECK:
        err, message = PREBOOK_CHECK[code]
        return CampusError(err, message)
    return CampusError("PAGE_CHANGED", f"图书馆预检返回了未知结果：{code[:20]!r}")


async def prebook(backend: PrebookBackend, contact: ContactStore, ctrlno: str, pickup: str | None, *,
                  confirm: bool) -> dict[str, Any]:
    if not re.fullmatch(r"\d{1,12}", ctrlno or ""):
        raise CampusError("NOT_FOUND", "书目编号（ctrlno）应该是数字，来自 library_search 结果里的 id")
    html, page_url = await backend.prebook_form(ctrlno)
    form = parse_prebook_form(html)
    if not form["hasForm"]:
        raise CampusError("PAGE_CHANGED", "预借登记页面上找不到表单")
    volume = "1" if form["hasVolume"] else ""  # 与页面 checkfb() 一致：有卷期下拉框时传 1

    code = (await backend.prebook_check(ctrlno, volume)).strip()
    if code != "0":
        raise check_error(code)

    choice = match_pickup(form["pickups"], pickup)
    if choice is None and confirm:
        raise CampusError("LIBRARY_PICKUP_REQUIRED", "提交前需要选定取书地点", options=[p["name"] for p in form["pickups"]])
    phone = contact.phone()
    if not phone:
        raise CampusError("CONTACT_REQUIRED", "图书馆预借需要手机号（用于到书通知）")
    email = form["prefilledEmail"]
    if not EMAIL_RE.match(email):
        raise CampusError("LIBRARY_EMAIL_REQUIRED", "图书馆账户里没有可用的邮箱", url=page_url)

    preview: dict[str, Any] = {
        "ctrlno": ctrlno, "book": form["bookInfo"],
        "pickup": choice["name"] if choice else None, "pickupId": choice["value"] if choice else None,
        "pickupOptions": form["pickups"],  # 确认卡片上的按钮
        "phone": mask_phone(phone), "email": mask_email(email), "rules": PREBOOK_RULES, "submitted": False,
    }
    if not confirm:
        return preview
    assert choice is not None

    before = _records_for(await my_prebooks(backend), ctrlno)
    result_html = await backend.prebook_submit(page_url, html, {"ddlfl": choice["value"], "txtphone": phone, "txtemail": email})
    alerts = page_alerts(result_html)
    after = _records_for(await my_prebooks(backend), ctrlno)
    if len(after) > len(before):
        return {**preview, "submitted": True, "record": after[0], "message": alerts[0] if alerts else None}
    # 列表里没有新记录：页面提示的原文带上（成功提示是“预借请求提交成功”，失败提示没有样例），不自动重试
    said = f"（图书馆页面提示：{alerts[0]}）" if alerts else ""
    raise CampusError("LIBRARY_PREBOOK_UNCONFIRMED", f"已提交，但“我的预借”里没有出现这条记录{said}", url=MY_PREBOOK_URL)


def _records_for(listing: dict[str, Any], ctrlno: str) -> list[dict[str, Any]]:
    return [r for r in listing["items"] if r["ctrlno"] == ctrlno]


async def my_prebooks(backend: PrebookBackend, page: int = 1) -> dict[str, Any]:
    data = parse_my_prebooks(await backend.prebook_list_page(page))
    return {**data, "url": MY_PREBOOK_URL}


async def find_record(backend: PrebookBackend, fid: str) -> dict[str, Any] | None:
    page, pages = 1, 1
    while page <= min(pages, MAX_LIST_PAGES):
        listing = await my_prebooks(backend, page)
        for r in listing["items"]:
            if r["fid"] == fid:
                return r
        pages, page = listing["pages"], page + 1
    return None


async def cancel_prebook(backend: PrebookBackend, fid: str, *, confirm: bool) -> dict[str, Any]:
    if not re.fullmatch(r"\d{1,12}", fid or ""):
        raise CampusError("NOT_FOUND", "预借记录号（fid）应该是数字，来自 library_my_prebooks 结果")
    record = await find_record(backend, fid)
    if record is None:
        raise CampusError("NOT_FOUND", "“我的预借”里没有这条可取消的记录（已取消、已处理的记录不能取消）")
    if not record["cancellable"]:
        raise CampusError("LIBRARY_NOT_CANCELLABLE", "当前状态不能取消预借")  # 原文来自 myfb.aspx 的 deletefb()
    if not confirm:
        return {**record, "cancelled": False}

    result = (await backend.prebook_delete(fid)).strip()
    if result == "0":
        raise CampusError("LIBRARY_CANCEL_FAILED", "图书馆返回“操作失败”")
    if result != "1":
        raise CampusError("PAGE_CHANGED", f"取消接口返回了未知结果：{result[:20]!r}")
    after = await find_record(backend, fid)
    if after is not None and after["cancellable"]:
        raise CampusError("LIBRARY_CANCEL_FAILED", "图书馆返回“操作成功”，但这条预借仍然可以取消，请到网页上确认", url=MY_PREBOOK_URL)
    return {**record, "cancelled": True, "cancellable": False}


# ------------------------------------------------------------------ 我的借阅（只读）
# 页面：我的图书馆 → 我的借书历史（user/bookborrowedhistory.aspx?page=，2026-11-23 用户保存的真实页面）。
# 还期为空的就是正借着的书，所以“我借了什么、哪天到期”不需要另一个页面。
# 能否续借、续借次数看“当前借阅情况和续借”（bookborrowed.aspx），见下面的 renew()。
# 历史按什么顺序排还没核实（真实页面只有一条），所以翻到最后一页或 LOAN_MAX_PAGES 为止，没翻完就如实说。
LOANS_URL = "https://www.lib.szu.edu.cn/opac/user/bookborrowed.aspx"  # 我的图书馆 → 当前借阅情况和续借（给用户续借用）
LOAN_HISTORY_URL = "https://www.lib.szu.edu.cn/opac/user/bookborrowedhistory.aspx"
LOAN_MAX_PAGES = 5
RETURNED_LIMIT = 20


class LoanBackend(Protocol):
    async def loan_history_page(self, page: int) -> str: ...  # bookborrowedhistory.aspx 的 HTML


async def my_loans(backend: LoanBackend, today: date, *, include_returned: bool = False) -> dict[str, Any]:
    """正借着的书（按应还日期排，带剩余天数、是否逾期）；include_returned 时附上最近还掉的书。"""
    items: list[dict[str, Any]] = []
    page, pages = 1, 1
    while page <= min(pages, LOAN_MAX_PAGES):
        data = parse_loan_history(await backend.loan_history_page(page))
        if data is None:
            raise CampusError("PAGE_CHANGED", "没有读到“我的借书历史”表格（可能图书馆登录跳转没有完成）", url=LOAN_HISTORY_URL)
        items += data["items"]
        pages, page = data["pages"], page + 1

    current = []
    for r in items:
        if r["returnedAt"]:
            continue
        try:
            left = (date.fromisoformat(r["dueDate"]) - today).days
        except (TypeError, ValueError):
            left = None
        current.append({**r, "daysLeft": left, "overdue": left is not None and left < 0})
    current.sort(key=lambda r: r["dueDate"] or "9999")
    out: dict[str, Any] = {
        "today": today.isoformat(),
        "current": current,
        "counts": {"current": len(current), "overdue": sum(r["overdue"] for r in current),
                   "dueWithin7Days": sum(r["daysLeft"] is not None and 0 <= r["daysLeft"] <= 7 for r in current)},
        "complete": page > pages,  # False = 历史太长没翻完，较早借出且未还的书可能没列出
        "renewUrl": LOANS_URL,
    }
    if include_returned:
        returned = sorted((r for r in items if r["returnedAt"]), key=lambda r: r["returnedAt"], reverse=True)
        out["returned"] = returned[:RETURNED_LIMIT]
        out["counts"]["returnedListed"] = len(out["returned"])
    return out


# ------------------------------------------------------------------ 续借（写操作：预览 → 卡片确认 → 提交 → 重读核实）
# 页面：我的图书馆 → 当前借阅情况和续借（user/bookborrowed.aspx，2026-11-23 用户保存的真实页面）。
# ASP.NET 表单：勾选每本书的复选框（name=ctl00$cpRight$borrowedRep$ctlNN$cbk，浏览器提交 "on"），
# 点“续借”（ctl00$cpRight$btnRenew）POST 回本页。提交后页面怎么提示还没见过，所以成功与否看重读后的应还日期是否往后推了，
# 不看提示文字（和预借“以我的预借里多一条记录为准”同一个思路）。
# 图书馆规则（官网“续借、预约、预借”页）：逾期未还的书、已被他人预约的书不能续借；单册一个借还周期只能续借一次。
RENEW_NOTE = "每本书在一个借期内只能续借一次，最迟应还期顺延（中文、外文图书 30 天，以借阅规则表为准）；续借后不能撤销。"


class RenewBackend(Protocol):
    async def renew_page(self) -> tuple[str, str]: ...                                    # (bookborrowed.aspx 的 HTML, 页面 URL)
    async def renew_submit(self, page_url: str, html: str, values: dict[str, str]) -> str: ...


def _renew_view(b: dict[str, Any], rules: dict[str, Any], today: date) -> dict[str, Any]:
    reason = None
    if b["dueDate"] and b["dueDate"] < today.isoformat():
        reason = "已逾期，不能续借，请尽快归还（逾期每册每天 0.1 元）"
    elif b["reservedBy"]:
        reason = "已被其他读者预约，不能续借"
    elif not b["checkbox"]:
        reason = f"图书馆页面显示“{b['renewCell']}”" if b["renewCell"] else "图书馆页面上这本书没有续借选项"
    try:
        left = (date.fromisoformat(b["dueDate"]) - today).days
    except (TypeError, ValueError):
        left = None
    return {"barcode": b["barcode"], "title": b["title"], "author": b["author"], "bookType": b["bookType"],
            "borrowedAt": b["borrowedAt"], "dueDate": b["dueDate"], "daysLeft": left,
            "renewable": reason is None, "reason": reason, "renewDays": (rules.get(b["bookType"] or "") or {}).get("renewDays")}


def _match_books(books: list[dict[str, Any]], wanted: list[str]) -> list[dict[str, Any]]:
    """wanted 里每一项是登录号，或书名里的关键词（“续借三体”）。对不上任何一本就报错，不猜。"""
    out: list[dict[str, Any]] = []
    for w in wanted:
        w = (w or "").strip()
        hits = [b for b in books if b["barcode"] == w] or [b for b in books if w and w.lower() in (b["title"] or "").lower()]
        if not hits:
            raise CampusError("NOT_FOUND", f"当前借阅里没有“{w}”", url=LOANS_URL)
        out += [h for h in hits if h not in out]
    return out


async def renew(backend: RenewBackend, today: date, books: list[str] | None, *, confirm: bool) -> dict[str, Any]:
    """confirm=False：列出当前借阅和每本能否续借（不能的写明原因），books 里点名的、能续借的预先选中。
    confirm=True：books 必须是登录号（由图从确认卡片的勾选写入），提交续借后重读页面核实。"""
    html, url = await backend.renew_page()
    page = parse_renew_page(html)
    if page is None:
        raise CampusError("PAGE_CHANGED", "没有读到“当前借阅情况”表格（可能图书馆登录跳转没有完成）", url=LOANS_URL)
    views = [_renew_view(b, page["rules"], today) for b in page["books"]]
    if not views:
        raise CampusError("NOT_FOUND", "你现在没有借着的书", url=LOANS_URL)
    renewable = [v for v in views if v["renewable"]]

    if not confirm:
        named = _match_books(views, books) if books else []
        if named and not any(v["renewable"] for v in named):
            raise CampusError("LIBRARY_NOT_RENEWABLE", "；".join(f"《{v['title']}》{v['reason']}" for v in named), url=LOANS_URL)
        if not renewable:
            raise CampusError("LIBRARY_NOT_RENEWABLE", "现在没有可以续借的书：" +
                              "；".join(f"《{v['title']}》{v['reason']}" for v in views), url=LOANS_URL)
        selected = [v["barcode"] for v in named if v["renewable"]] or ([renewable[0]["barcode"]] if len(renewable) == 1 else [])
        return {"books": views, "selected": selected, "note": RENEW_NOTE, "renewUrl": LOANS_URL}

    wanted = list(dict.fromkeys(books or []))
    if not wanted:
        raise CampusError("LIBRARY_RENEW_NOTHING_SELECTED", "没有选择要续借的书")
    by_code = {b["barcode"]: b for b in page["books"]}
    view_by_code = {v["barcode"]: v for v in views}
    for code in wanted:
        if code not in by_code:
            raise CampusError("NOT_FOUND", f"当前借阅里没有登录号 {code}（可能已经归还），请重新预览", url=LOANS_URL)
        if not view_by_code[code]["renewable"]:
            raise CampusError("LIBRARY_NOT_RENEWABLE", f"《{by_code[code]['title']}》{view_by_code[code]['reason']}", url=LOANS_URL)
    if not page["hasRenewButton"]:
        raise CampusError("PAGE_CHANGED", "页面上没有“续借”按钮", url=LOANS_URL)

    text = await backend.renew_submit(url, html, {by_code[c]["checkbox"]: "on" for c in wanted})
    alerts = page_alerts(text)
    after = parse_renew_page((await backend.renew_page())[0])
    after_by_code = {b["barcode"]: b for b in (after or {}).get("books", [])}
    done, failed = [], []
    for c in wanted:
        old, new = by_code[c], after_by_code.get(c)
        if new and new["dueDate"] and old["dueDate"] and new["dueDate"] > old["dueDate"]:
            done.append({"barcode": c, "title": old["title"], "oldDueDate": old["dueDate"], "newDueDate": new["dueDate"]})
        else:
            failed.append(old["title"])
    if failed:
        said = f"（图书馆提示：{'；'.join(alerts)}）" if alerts else ""
        ok = f"已续借成功：{'、'.join('《' + d['title'] + '》' for d in done)}；" if done else ""
        raise CampusError("LIBRARY_RENEW_UNCONFIRMED",
                          f"{ok}{'、'.join('《' + t + '》' for t in failed)} 的应还日期没有变化，续借可能没有成功{said}", url=LOANS_URL)
    return {"renewed": done, "alerts": alerts}
