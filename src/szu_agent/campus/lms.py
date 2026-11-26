"""畅课（TronClass，lms.szu.edu.cn）：我的课程、每门课的作业（交没交、分数、截止时间）。

登录：不用另写。lms 未登录时 302 到 identity.szu.edu.cn（Keycloak，client_id=Tronclass），
它再把人转给 authserver（统一认证）——带着 CASTGC 就能一路自动跳回来（2026-11-18 容器里实测跳转链）。
登录后 lms 发 session（HttpOnly）和 role_token 两个 Cookie，有效期 1 天。

接口（2026-11-18 用户浏览器抓包）：
  POST /api/my-courses              JSON {page, page_size, fields, conditions}，返回 {courses, page, pages, total}
  GET  /api/courses/{id}/homework-activities?conditions={"itemsSortBy":...}&page=1&page_size=20&reloadPage=false
                                    返回 {homework_activities, page, pages, total}；分数在每条作业的 score（字符串，未评分为 null）
  （/api/notifications 是右上角铃铛通知；助教账号收到的是“有学生交了作业”，不是自己的作业，不用）
  GET  /api/homework/{id}/student-submissions?need_uploads_size=true（2026-11-26 抓包，助教视角）
                                    {submissions:[{id(提交 id), created_by:{id(学生 id)}, created_at, instructor_score, score,
                                    instructor_comment, is_redo, is_resubmitted, marked_submitted, attachments_size}]}
                                    只有交了的人，没有姓名
  GET  /api/activities/{id}/homework-scores（同上）{homework_scores:[{student_id, score, final_score, instructor_comment}]}
  POST /api/course/{id}/enrollments（同上，班级成员页）JSON {fields}，返回 {enrollments:[{id, roles:[...], user:{id, name, ...}}]}
                                    一次返回全部（不分页）；roles 里有 instructor / instructor_assistant（老师、助教），其余是学生。
                                    浏览器的 fields 还要了学号、邮箱、班级等，这里只要 id,user(id,name),roles（UNVERIFIED：
                                    `szu-agent check lms` 对比两种 fields 返回的人数）
  GET  /api/homeworks/{id}/logs?log_type=make_up_homework（2026-11-26 抓包，注意是 homeworks 复数）补交操作日志：
                                    {logs:[{created_at, log_type, target_id, req_json:{closed_time, student_ids, group_ids, homework_id},
                                    data:{comment, student_ids}, students:[姓名], user_name(操作人)}]}——只取编号和截止时间，姓名不取
  PUT  /api/homework/{id}/make-up-homework（2026-11-26 抓包，助教视角）给指定学生开补交：
                                    JSON {closed_time:"2026-11-28T13:32:00Z"(UTC，精确到分), student_ids:[畅课内部学生 id],
                                    group_ids:[], submission_ids:[], homework_id}；成功返回 {"message":"已成功设定补交作业"}
                                    （homework_id 就是 homework-activities 里作业的 id）

未验证（UNVERIFIED，`szu-agent check lms` 会检查）：浏览器请求 my-courses 时 conditions 里带了学年 / 学期的内部编号
（academic_year_id=[5]、semester_id=[9]），编号从哪个接口来还没抓到；这里不带这两项，拿全部课程后按每门课自带的
semester.name（如“2026-2027第一学期”）自己筛学期。

隐私：课程里的 instructor_assistants / assistants（助教名单，可能就是用户本人）在解析层丢掉；只保留授课教师姓名
（和课表里的“老师”一样）。用户在畅课里的内部 id（Cookie / role_token 里的 uid）不用、不存、不返回。
"""

from __future__ import annotations

import asyncio
import json
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any

from .errors import CampusError

LMS = "https://lms.szu.edu.cn"
LMS_HOME = f"{LMS}/user/index"
CST = timezone(timedelta(hours=8))

# 照抄浏览器的 fields（决定返回哪些字段）
COURSE_FIELDS = (
    "id,name,course_code,cover,compulsory,is_instructor,url,instructors(id,name,avatar_big_url),department(id,name),"
    "grade(id,name),klass(id,name),assistants(id,name),instructor_assistants(id,name),course_type,credit,"
    "course_attributes(teaching_class_name,student_count,audience_type),audit_status,user_stick_course_record,"
    "imported_from,start_date,end_date,public_scope,semester(id,name),is_mute,can_withdraw_course,created_user(id)"
)
# 浏览器的 conditions 去掉 academic_year_id / semester_id（见模块说明）
COURSE_CONDITIONS = {"keyword": "", "classify_type": "recently_started", "course_tab": "student_list"}
COURSE_PAGE_SIZE = 50   # 浏览器是 10
HOMEWORK_CONDITIONS = json.dumps({"itemsSortBy": {"predicate": "module", "reverse": False}}, separators=(",", ":"))
HOMEWORK_PAGE_SIZE = 20  # 照抄浏览器
MAX_PAGES = 10
REDIRECTS = (301, 302, 303, 307, 308)
_CN_NUM = {"一": "1", "二": "2", "三": "3"}


# ------------------------------------------------------------------ HTTP

async def enter(http: Any) -> None:
    """打开畅课首页，走一遍单点登录（lms → identity → authserver → 回来），拿到 lms 的 session Cookie。"""
    from .debuglog import where

    resp = await http.request("GET", LMS_HOME)
    if resp.url.host != "lms.szu.edu.cn":
        raise CampusError("PAGE_CHANGED", f"畅课登录没有跳回畅课（停在 {where(resp.url)}）", url=LMS_HOME)


async def api(http: Any, method: str, path: str, *, cache: bool = True, **kw: Any) -> Any:
    """调用畅课接口。不自动跟随跳转：没有 session 时接口会 302 去登录，
    httpx 跟随 302 会把 POST 改成 GET，最后拿到的不是我们要的结果；所以看到跳转就先 enter() 再重发一次。"""
    headers = {"Accept": "application/json, text/plain, */*", "Referer": LMS_HOME}
    for attempt in (0, 1):
        try:
            resp = await http.request(method, f"{LMS}{path}", follow_redirects=False, cache=cache, headers=headers, **kw)
        except CampusError as exc:
            if exc.code != "PERMISSION_DENIED" or exc.details.get("status") != 401 or attempt:
                raise
            await enter(http)
            continue
        if resp.status_code in REDIRECTS:
            if attempt:
                break
            await enter(http)
            continue
        try:
            return resp.json()
        except ValueError as exc:
            raise CampusError("PAGE_CHANGED", f"畅课接口 {path.split('?')[0]} 没有返回 JSON", url=LMS_HOME) from exc
    raise CampusError("PAGE_CHANGED", "登录畅课后接口仍然要求登录", url=LMS_HOME)


async def fetch_courses(http: Any) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for page in range(1, MAX_PAGES + 1):
        body = await api(http, "POST", "/api/my-courses", json={
            "page": page, "page_size": COURSE_PAGE_SIZE, "fields": COURSE_FIELDS, "conditions": COURSE_CONDITIONS})
        chunk, pages = _page(body, "courses", "我的课程")
        rows += chunk
        if page >= pages or not chunk:
            break
    return rows


async def fetch_homework(http: Any, course_id: int) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for page in range(1, MAX_PAGES + 1):
        body = await api(http, "GET", f"/api/courses/{int(course_id)}/homework-activities", params={
            "conditions": HOMEWORK_CONDITIONS, "page": str(page), "page_size": str(HOMEWORK_PAGE_SIZE), "reloadPage": "false"})
        chunk, pages = _page(body, "homework_activities", "作业列表")
        rows += chunk
        if page >= pages or not chunk:
            break
    return rows


ENROLL_FIELDS = "id,user(id,name),roles"  # 只要编号和姓名；学号、邮箱等根本不请求
TEACHER_ROLES = {"instructor", "instructor_assistant"}
MAKE_UP_OK = "已成功设定补交作业"


async def fetch_enrollments(http: Any, course_id: int) -> list[dict[str, Any]]:
    body = await api(http, "POST", f"/api/course/{int(course_id)}/enrollments", json={"fields": ENROLL_FIELDS})
    return _page(body, "enrollments", "班级成员")[0]


async def fetch_makeup_logs(http: Any, homework_id: int) -> list[dict[str, Any]]:
    body = await api(http, "GET", f"/api/homeworks/{int(homework_id)}/logs", params={"log_type": "make_up_homework"})
    return _page(body, "logs", "补交记录")[0]


async def fetch_submissions(http: Any, homework_id: int) -> list[dict[str, Any]]:
    body = await api(http, "GET", f"/api/homework/{int(homework_id)}/student-submissions", params={"need_uploads_size": "true"})
    return _page(body, "submissions", "作业提交名单")[0]


def utc_minute(local: datetime) -> str:
    """北京时间（无时区）→ 接口要的 UTC 写法“2026-11-28T13:32:00Z”（浏览器发的是整分）。"""
    dt = local.replace(tzinfo=CST) if local.tzinfo is None else local
    return dt.astimezone(timezone.utc).replace(second=0, microsecond=0).strftime("%Y-%m-%dT%H:%M:00Z")


async def make_up_homework(http: Any, homework_id: int, student_ids: list[int], closed: datetime) -> str:
    """给学生开补交（写操作，调用方负责预览 + 确认）。请求体照抄浏览器，按学生开补交时 group_ids / submission_ids 为空。"""
    ids = [int(i) for i in student_ids]
    if not ids:
        raise CampusError("BAD_ARGUMENT", "没有选要补交的学生")
    body = await api(http, "PUT", f"/api/homework/{int(homework_id)}/make-up-homework", cache=False, json={
        "closed_time": utc_minute(closed), "student_ids": ids, "group_ids": [], "submission_ids": [],
        "homework_id": int(homework_id)})
    message = str(body.get("message") or "") if isinstance(body, dict) else ""
    if message != MAKE_UP_OK:
        raise CampusError("LMS_MAKEUP_FAILED", f"畅课没有确认补交设置成功：{message or '（没有提示）'}", url=LMS_HOME)
    http.clear_cache()  # 作业列表 / 提交名单可能已缓存，设置后要重读
    return message


def _page(body: Any, key: str, what: str) -> tuple[list[dict[str, Any]], int]:
    if not isinstance(body, dict) or not isinstance(body.get(key), list):
        raise CampusError("PAGE_CHANGED", f"畅课{what}接口返回的结构和预期不一致", url=LMS_HOME)
    try:
        pages = int(body.get("pages") or 1)
    except (TypeError, ValueError):
        pages = 1
    return [r for r in body[key] if isinstance(r, dict)], pages


# ------------------------------------------------------------------ 解析（纯函数）

def lms_term_key(name: str | None) -> str | None:
    """畅课学期名“2026-2027第一学期” → “20261”（和 term_key("2026-2027-1")、研究生院学期代码同一种写法）。"""
    m = re.search(r"(\d{4})\s*-\s*\d{4}\D*?第?([一二三123])\s*学期", name or "")
    return m[1] + _CN_NUM.get(m[2], m[2]) if m else None


def normalize_course(c: dict[str, Any]) -> dict[str, Any]:
    """白名单取字段。助教名单（instructor_assistants / assistants）不取：里面可能就是用户本人。"""
    sem = c.get("semester") if isinstance(c.get("semester"), dict) else {}
    dept = c.get("department") if isinstance(c.get("department"), dict) else {}
    return {
        "id": c.get("id"),
        "name": str(c.get("name") or "").strip(),
        "term": sem.get("name"),
        "termKey": lms_term_key(sem.get("name")),
        # is_instructor=true：这门课里是老师或助教（抓包里助教账号就是 true），作业列表看到的不是“我的作业”
        "role": "teaching" if c.get("is_instructor") else "student",
        "teachers": [str(t.get("name")) for t in c.get("instructors") or [] if isinstance(t, dict) and t.get("name")],
        "department": dept.get("name"),
        "credit": c.get("credit"),
        "startDate": c.get("start_date"),
        "url": str(c.get("url") or f"{LMS}/course/{c.get('id')}/index").replace(":443/", "/"),
    }


def to_beijing(ts: str | None) -> datetime | None:
    """接口时间是 UTC（“2025-10-26T15:59:00Z”）→ 北京时间（无时区）。"""
    if not ts:
        return None
    try:
        dt = datetime.fromisoformat(str(ts).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(CST).replace(tzinfo=None)


def _text(html: str | None, limit: int = 150) -> str | None:
    if not html:
        return None
    from bs4 import BeautifulSoup

    text = re.sub(r"\s+", " ", BeautifulSoup(html, "html.parser").get_text(" ", strip=True)).strip()
    return (text[:limit] + "…" if len(text) > limit else text) or None


def normalize_homework(a: dict[str, Any], now: datetime) -> dict[str, Any]:
    """学生视角：交没交、分数。字段来自 2026-11-18 抓包（学生身份的课：submitted / score / deadline 都有）。"""
    deadline = to_beijing(a.get("deadline") or a.get("end_time"))
    start = to_beijing(a.get("start_time"))
    submitted = bool(a.get("submitted"))
    closed = bool(a.get("is_closed")) or (deadline is not None and deadline < now)
    if submitted:
        status = "已交"
    elif start and start > now:
        status = "未开始"
    elif closed:
        status = "可补交" if a.get("can_make_up_homework") else "已截止未交"
    else:
        status = "待交"
    score = a.get("score")
    data = a.get("data") if isinstance(a.get("data"), dict) else {}
    return {
        "id": a.get("id"),
        "title": str(a.get("title") or "").strip(),
        "status": status,
        "score": str(score) if score not in (None, "") else None,  # 照网页显示；null = 未评分
        "deadline": deadline.strftime("%Y-%m-%d %H:%M") if deadline else None,
        "startTime": start.strftime("%Y-%m-%d %H:%M") if start else None,
        "submitCount": a.get("user_submit_count"),
        "groupWork": bool(a.get("submit_by_group")),
        "note": _text(data.get("description")),
        "attachments": [str(u.get("name")) for u in a.get("uploads") or [] if isinstance(u, dict) and u.get("name")],
        "_deadline": deadline,
    }


def normalize_teaching_homework(a: dict[str, Any], now: datetime) -> dict[str, Any]:
    """老师 / 助教视角（is_instructor=true 的课）：接口不给 submitted / score / deadline，
    给的是全班的 submitted_count / unsubmitted_count / scored_count（2026-11-18 真实账号自检看到的字段）。
    只有人数，没有学生名单。"""
    end = to_beijing(a.get("deadline") or a.get("end_time"))
    start = to_beijing(a.get("start_time"))
    if start and start > now:
        status = "未开始"
    elif a.get("is_closed") or (end is not None and end < now):
        status = "已截止"
    else:
        status = "进行中"

    def count(key: str) -> int | None:
        v = a.get(key)
        return v if isinstance(v, int) else None
    return {
        "id": a.get("id"),
        "title": str(a.get("title") or "").strip(),
        "status": status,
        "deadline": end.strftime("%Y-%m-%d %H:%M") if end else None,
        "submittedCount": count("submitted_count"),
        "unsubmittedCount": count("unsubmitted_count"),
        "scoredCount": count("scored_count"),
    }


# ------------------------------------------------------------------ 助教：班级名单、补交（纯函数）
# 这里处理的是“别人”的数据：只留畅课内部编号（补交要用）和姓名（用户点名、卡片显示要用），学号等字段根本不请求；
# 名单只在内存里（http 的 5 分钟缓存，按用户分开），不落盘。交给模型的只有用户点了名的学生。

def makeup_windows(logs: list[dict[str, Any]]) -> dict[int, datetime]:
    """补交日志 → {学生编号: 补交截止（北京时间）}。同一个人开过几次，以最后一次操作为准。"""
    out: dict[int, tuple[str, datetime]] = {}
    for log in logs:
        if log.get("log_type", "make_up_homework") != "make_up_homework":
            continue
        req = log.get("req_json") if isinstance(log.get("req_json"), dict) else {}
        data = log.get("data") if isinstance(log.get("data"), dict) else {}
        closed = to_beijing(req.get("closed_time"))
        made = str(log.get("created_at") or "")
        if not closed:
            continue
        for sid in {*(req.get("student_ids") or []), *(data.get("student_ids") or [])}:
            if isinstance(sid, int) and (sid not in out or made >= out[sid][0]):
                out[sid] = (made, closed)
    return {sid: closed for sid, (_, closed) in out.items()}


def build_roster(enrollments: list[dict[str, Any]], submissions: list[dict[str, Any]],
                 deadline: datetime | None = None, makeup: dict[int, datetime] | None = None,
                 now: datetime | None = None) -> list[dict[str, Any]]:
    """全班学生 + 交没交。老师 / 助教不算；同一个学生交过多次取最新一次。
    status：已交 / 补交（交了，但在截止之后）/ 要求补交（没交，补交还没到期）/ 未交。

    “要求补交”= 没交 + 补交日志里这个人最后一次补交的截止时间还没到（makeup_windows）。2026-11-26 晚上：
    11-23 开的两批补交 11-26 白天到期，页面上那批人不再是“要求补交”；当晚开的 8 人（到 11-28）+ 当天早些开的 2 人 = 页面 10 人。

    “补交”= 截止（作业的 end_time）之后提交的：2026-11-26 真实作业（截止 11-22 23:59）已交 154 条里截止后 20 条，
    等于页面筛选“补交”的 20 人（截图里提交时间全在 11.23 之后）；is_resubmitted=true 只有 7 条，对不上。
    “打回重做”（is_redo？）没有真实例子对照，不分。

    提交名单里 marked_submitted=false 的不算交了：两次真实作业里 true 的条数都正好等于学校自己的 submitted_count。
    这些 false 记录有附件、提交时间在截止前，像是“传了附件没正式提交”，含义没核实。
    “要求补交”**不是**看它：给 8 人开补交后，页面“要求补交”10 人，提交名单里 false 仍是 3 条、也没有这 8 人的记录。"""
    latest: dict[int, dict[str, Any]] = {}
    for s in submissions:
        sid = (s.get("created_by") or {}).get("id") if isinstance(s.get("created_by"), dict) else None
        if isinstance(sid, int) and (sid not in latest or str(s.get("created_at") or "") > str(latest[sid].get("created_at") or "")):
            latest[sid] = s
    out = []
    for e in enrollments:
        user = e.get("user") if isinstance(e.get("user"), dict) else {}
        uid, name = user.get("id"), str(user.get("name") or "").strip()
        if not isinstance(uid, int) or not name or TEACHER_ROLES & set(e.get("roles") or []):
            continue
        sub = latest.get(uid)
        submitted = sub is not None and sub.get("marked_submitted") is not False
        at = to_beijing(sub.get("created_at")) if submitted else None
        late = bool(at and deadline and at > deadline)
        until = (makeup or {}).get(uid)
        requested = not submitted and until is not None and now is not None and until > now
        out.append({"id": uid, "name": name, "submitted": submitted,
                    "status": ("补交" if late else "已交") if submitted else "要求补交" if requested else "未交",
                    "makeupUntil": until.strftime("%Y-%m-%d %H:%M") if requested else None,
                    "submittedAt": at.strftime("%Y-%m-%d %H:%M") if at else None,
                    "score": sub.get("instructor_score") if submitted else None})
    return out


def match_students(roster: list[dict[str, Any]], names: list[str]) -> tuple[list[dict[str, Any]], list[int], list[str]]:
    """按姓名找学生：同名的全列出来让用户在卡片上选；姓名完全一样且只有一个人时预先勾选。
    完全一样的没有才按包含找（“小明”能找到“黄小明”），这种也要用户自己勾。返回 (候选, 预选 id, 没找到的名字)。"""
    picked: dict[int, dict[str, Any]] = {}
    selected: list[int] = []
    missing: list[str] = []
    for raw in names:
        q = _norm(raw)
        if not q:
            continue
        exact = [r for r in roster if _norm(r["name"]) == q]
        hits = exact or [r for r in roster if q in _norm(r["name"])]
        if not hits:
            missing.append(raw.strip())
            continue
        for r in hits:
            picked.setdefault(r["id"], r)
        if len(exact) == 1 and not exact[0]["submitted"]:
            selected.append(exact[0]["id"])
    return list(picked.values()), list(dict.fromkeys(selected)), missing


def parse_deadline(text: str | None) -> datetime | None:
    """“2026-11-28 23:59” / “2026-11-28T23:59” / “2026/11/28 23:59”（北京时间）。只写日期 = 当天 23:59。"""
    if not text:
        return None
    m = re.fullmatch(r"\s*(\d{4})[-/.](\d{1,2})[-/.](\d{1,2})(?:[ T](\d{1,2}):(\d{2}))?\s*", text)
    if not m:
        raise CampusError("BAD_DATE", f"补交截止时间“{text}”看不懂，请用“2026-11-28 23:59”这样的写法")
    y, mo, d, h, mi = m.groups()
    try:
        return datetime(int(y), int(mo), int(d), int(h) if h else 23, int(mi) if mi else 59)
    except ValueError as exc:
        raise CampusError("BAD_DATE", f"补交截止时间“{text}”不是有效的日期") from exc


def deadline_options(now: datetime, wanted: datetime | None) -> list[dict[str, str]]:
    """卡片上的截止时间按钮：用户说了时间就放第一个，另外给明天 / 3 天后 / 一周后的 23:59。"""
    opts: list[datetime] = [wanted] if wanted else []
    for days in (1, 3, 7):
        d = datetime.combine(now.date() + timedelta(days=days), datetime.min.time()).replace(hour=23, minute=59)
        if d not in opts:
            opts.append(d)
    names = {1: "明天", 3: "3 天后", 7: "一周后"}
    out = []
    for d in opts:
        delta = (d.date() - now.date()).days
        label = f"{names[delta]} {d:%m-%d %H:%M}" if d != wanted and delta in names else f"{d:%m-%d %H:%M}"
        out.append({"value": d.strftime("%Y-%m-%d %H:%M"), "label": label})
    return out


def find_homework(rows: list[dict[str, Any]], query: str) -> dict[str, Any]:
    """作业标题：完全一样优先，否则包含；多个时报错并列出标题让用户说清。"""
    rows = [a for a in rows if a.get("published", True)]
    q = _norm(query)
    hits = [a for a in rows if str(a.get("id")) == query.strip() or _norm(str(a.get("title") or "")) == q] \
        or [a for a in rows if q and q in _norm(str(a.get("title") or ""))]
    titles = [str(a.get("title") or "") for a in rows][:30]
    if not hits:
        raise CampusError("NOT_FOUND", f"这门课里没有找到作业“{query}”", homework=titles)
    if len(hits) > 1:
        raise CampusError("AMBIGUOUS", f"“{query}”对应多个作业，请说清是哪一个", homework=[str(a.get("title")) for a in hits])
    return hits[0]


async def teaching_homework(load_courses, load_homework, course: str, homework: str, now: datetime,
                            what: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """用户当老师 / 助教的某门课里的某次作业。what 用在报错里（“给别人开补交”“看提交名单”）。"""
    courses = [normalize_course(c) for c in await load_courses()]
    picked = [c for c in find_courses(courses, course) if c["role"] == "teaching"]
    if not picked:
        teaching = [c["name"] for c in pick_term(courses, None, now.date())[0] if c["role"] == "teaching"]
        if find_courses(courses, course):
            raise CampusError("PERMISSION_DENIED", f"你在“{course}”里是学生，只有老师或助教才能{what}", teaching=teaching)
        raise CampusError("NOT_FOUND", f"没有找到你当老师或助教的课程“{course}”", teaching=teaching)
    if len(picked) > 1:
        raise CampusError("AMBIGUOUS", f"“{course}”对应多门课，请说清是哪一门", courses=[c["name"] for c in picked])
    c = picked[0]
    return c, find_homework(await load_homework(c["id"]), homework)


# 已交 = 交了的都算（含截止后交的“补交”）
# 未交 = 没交的都算（含“要求补交”）
ROSTER_FILTER = {"未交": lambda r: not r["submitted"], "要求补交": lambda r: r["status"] == "要求补交",
                 "已交": lambda r: r["submitted"], "补交": lambda r: r["status"] == "补交", "全部": lambda r: True}


async def roster_report(load_courses, load_homework, load_roster, *, course: str, homework: str,
                        status: str, now: datetime) -> dict[str, Any]:
    """助教看某次作业的名单：未交 = 班级成员里的学生减去提交名单里的人；已交带提交时间。只有姓名，不带学号。
    状态见 build_roster（“打回重做”没核实，不分）。"""
    c, hw = await teaching_homework(load_courses, load_homework, course, homework, now, "看全班的提交名单")
    end = to_beijing(hw.get("deadline") or hw.get("end_time"))
    roster = await load_roster(c["id"], hw["id"], end, now)
    rows = [r for r in roster if ROSTER_FILTER[status](r)]
    return {
        "course": c["name"], "homework": str(hw.get("title") or ""),
        "deadline": end.strftime("%Y-%m-%d %H:%M") if end else None,
        "counts": {"students": len(roster), "submitted": sum(r["submitted"] for r in roster),
                   "unsubmitted": sum(not r["submitted"] for r in roster),
                   "makeupRequested": sum(r["status"] == "要求补交" for r in roster),
                   "late": sum(r["status"] == "补交" for r in roster)},
        "status": status,
        "students": [{"name": r["name"], "status": r["status"], **({"submittedAt": r["submittedAt"]} if r["submitted"] else {}),
                      **({"makeupUntil": r["makeupUntil"]} if r["makeupUntil"] else {})} for r in rows],
        "url": f"{LMS}/course/{c['id']}/learning-activity",
    }


async def makeup_preview(load_courses, load_homework, load_roster, *, course: str, homework: str,
                         students: list[str], deadline: str | None, now: datetime) -> dict[str, Any]:
    """预览给学生开补交（不提交）。只能是用户当老师 / 助教的课。"""
    c, hw = await teaching_homework(load_courses, load_homework, course, homework, now, "给别人开补交")
    wanted = parse_deadline(deadline)
    if wanted and wanted <= now:
        raise CampusError("BAD_DATE", f"补交截止时间 {wanted:%Y-%m-%d %H:%M} 已经过了")
    end = to_beijing(hw.get("deadline") or hw.get("end_time"))
    roster = await load_roster(c["id"], hw["id"], end, now)
    candidates, selected, missing = match_students(roster, students)
    if not candidates:
        raise CampusError("NOT_FOUND", f"{c['name']}的学生名单里没有{'、'.join(missing) or '这个人'}，请核对姓名")
    end = to_beijing(hw.get("deadline") or hw.get("end_time"))
    options = deadline_options(now, wanted)
    return {
        "course": c["name"], "homework": str(hw.get("title") or ""), "homeworkId": hw["id"],
        "originalDeadline": end.strftime("%Y-%m-%d %H:%M") if end else None,
        "students": [{k: v for k, v in r.items() if k != "score"} for r in candidates],
        "selected": selected, "notFound": missing,
        "deadlineOptions": options, "deadline": options[0]["value"],
        "url": f"{LMS}/course/{c['id']}/learning-activity",
    }


# ------------------------------------------------------------------ 选课程 / 学期

def _norm(text: str) -> str:
    return re.sub(r"\s+", "", text).lower()


def term_list(courses: list[dict[str, Any]]) -> list[tuple[str, str]]:
    """[(termKey, 学期名)]，新学期在前。"""
    seen: dict[str, str] = {}
    for c in courses:
        if c["term"]:
            seen.setdefault(c["termKey"] or c["term"], c["term"])
    return sorted(seen.items(), key=lambda kv: kv[0], reverse=True)


def current_term_key(courses: list[dict[str, Any]], today: date) -> str | None:
    """校历上今天所在（假期里是下一个）学期，畅课里有这个学期的课就用它；否则用课程里最新的学期。"""
    from ..knowledge.calendar import default_calendar
    from .parsers import term_key

    terms = term_list(courses)
    cal = default_calendar().relevant_term(today)
    if cal and any(k == term_key(cal.id) for k, _ in terms):
        return term_key(cal.id)
    return terms[0][0] if terms else None


def pick_term(courses: list[dict[str, Any]], term: str | None, today: date) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """term：None = 当前学期；“all” = 全部；其他 = “2026-2027-1”“20261”或学期名的一部分。"""
    from .parsers import term_key

    terms = term_list(courses)
    meta: dict[str, Any] = {"availableTerms": [n for _, n in terms]}
    if term == "all":
        meta["term"] = "全部学期"
        return courses, meta
    if term:
        want = term_key(term)
        keys = [k for k, n in terms if want == k or want in _norm(n)]
    else:
        keys = [k] if (k := current_term_key(courses, today)) else []
    if not keys:
        meta["term"] = None
        if term:
            meta["hint"] = f"畅课里没有“{term}”的课程，可选的学期见 availableTerms"
        return [], meta
    meta["term"] = dict(terms)[keys[0]]
    return [c for c in courses if (c["termKey"] or c["term"]) in keys], meta


def find_courses(courses: list[dict[str, Any]], query: str) -> list[dict[str, Any]]:
    """课程名的一部分（忽略空格大小写）或课程 id；多个学期都有同名课时只取最新学期的。"""
    q = _norm(query)
    hits = [c for c in courses if str(c["id"]) == query.strip() or (q and q in _norm(c["name"]))]
    if not hits:
        return []
    latest = max(c["termKey"] or "" for c in hits)
    return [c for c in hits if (c["termKey"] or "") == latest]


def build_homework_report(picked: list[dict[str, Any]], homework: dict[Any, list[dict[str, Any]]],
                          now: datetime, *, pending_only: bool = False) -> dict[str, Any]:
    groups, pending = [], []
    counts = {"total": 0, "submitted": 0, "pending": 0, "missed": 0, "unscored": 0}
    for c in picked:
        rows = [a for a in homework.get(c["id"], []) if a.get("published", True)]
        if c["role"] == "teaching":  # 用户当老师 / 助教的课：只给全班人数，不算进“我的作业”
            groups.append({"course": c["name"], "term": c["term"], "url": f"{LMS}/course/{c['id']}/homework", "role": "teaching",
                           **({} if pending_only else {"homework": [normalize_teaching_homework(a, now) for a in rows]})})
            continue
        items = [normalize_homework(a, now) for a in rows]
        for h in items:
            counts["total"] += 1
            counts["submitted"] += h["status"] == "已交"
            counts["missed"] += h["status"] == "已截止未交"
            counts["unscored"] += h["status"] == "已交" and h["score"] is None
            if h["status"] in ("待交", "可补交", "未开始"):
                counts["pending"] += 1
                left = h["_deadline"] - now if h["_deadline"] else None
                pending.append({"course": c["name"], "title": h["title"], "status": h["status"], "deadline": h["deadline"],
                                "hoursLeft": round(left.total_seconds() / 3600, 1) if left and left.total_seconds() > 0 else None,
                                "note": h["note"], "_deadline": h["_deadline"]})
        group: dict[str, Any] = {"course": c["name"], "term": c["term"], "url": f"{LMS}/course/{c['id']}/homework"}
        if not pending_only:
            group["homework"] = [{k: v for k, v in h.items() if not k.startswith("_")} for h in items]
        groups.append(group)
    pending.sort(key=lambda p: p["_deadline"] or datetime.max)
    return {
        "now": now.strftime("%Y-%m-%d %H:%M"),
        "counts": counts,
        "pending": [{k: v for k, v in p.items() if not k.startswith("_")} for p in pending],
        "courses": groups,
    }


# ------------------------------------------------------------------ 对外（RealCampus / MockCampus 共用）

async def courses_report(load_courses, term: str | None, today: date) -> dict[str, Any]:
    courses = [normalize_course(c) for c in await load_courses()]
    picked, meta = pick_term(courses, term, today)
    return {**meta, "courses": picked, "url": LMS_HOME}


async def homework_report(load_courses, load_homework, *, course: str | None, term: str | None,
                          pending_only: bool, now: datetime) -> dict[str, Any]:
    """course 不填：这个学期（term）所有“我是学生”的课；填了：按课程名找（term 不填时在全部学期里找，取最新学期的）。"""
    courses = [normalize_course(c) for c in await load_courses()]
    if course:
        pool, meta = pick_term(courses, term, now.date()) if term else (courses, {"availableTerms": [n for _, n in term_list(courses)]})
        picked = find_courses(pool, course)
        if not picked:
            current, _ = pick_term(courses, None, now.date())
            raise CampusError("NOT_FOUND", f"畅课里没有找到课程“{course}”", courses=[c["name"] for c in current][:20],
                              availableTerms=meta.get("availableTerms"))
        meta["term"] = picked[0]["term"]
    else:
        picked, meta = pick_term(courses, term, now.date())
        teaching = [c["name"] for c in picked if c["role"] == "teaching"]
        picked = [c for c in picked if c["role"] == "student"]
        if not picked and meta.get("term"):
            # 2026-11-18 真实账号：研究生这学期畅课上只有一门当助教的课
            meta["note"] = (f"{meta['term']}畅课上没有你以学生身份上的课"
                            + (f"（{'、'.join(teaching)} 是你当老师或助教的课，可以点名查全班提交情况）" if teaching else ""))
    lists = await asyncio.gather(*(load_homework(c["id"]) for c in picked))
    report = build_homework_report(picked, {c["id"]: rows for c, rows in zip(picked, lists)}, now, pending_only=pending_only)
    return {**meta, **report, "url": LMS_HOME}
