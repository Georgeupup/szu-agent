"""畅课（lms.szu.edu.cn）：单点登录、请求参数、解析、学期 / 课程选择、隐私。

样例结构照 2026-11-18 用户浏览器抓包，课程名、老师、id 都换成了假的。
"""

from __future__ import annotations

import json
from datetime import date, datetime
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from szu_agent.campus import CampusError, SessionStore
from szu_agent.campus import lms
from szu_agent.campus.http import CampusHttp
from szu_agent.campus.service import RealCampus

from .conftest import mock_login


def course(cid, name, sem_id, sem_name, *, teaching=False):
    return {
        "id": cid, "name": name, "course_code": f"20262027{cid}", "is_instructor": teaching, "compulsory": True,
        "instructors": [{"avatar_big_url": "", "id": 6001, "name": "李老师"}],
        "instructor_assistants": [{"id": 100001, "name": "张三"}, {"id": 100002, "name": "王五"}] if teaching else [],
        "assistants": [], "department": {"id": 56, "name": "计算机与软件学院"}, "credit": None,
        "semester": {"id": sem_id, "name": sem_name}, "start_date": "2026-08-31", "end_date": None,
        "url": f"https://lms.szu.edu.cn:443/course/{cid}/index", "created_user": {"id": 58000},
    }


COURSES = [
    course(501, "计算机网络", 9, "2026-2027第一学期"),
    course(502, "大学计算机", 9, "2026-2027第一学期", teaching=True),
    course(401, "无线网络技术", 7, "2025-2026第一学期"),
]


def homework(hid, title, deadline, *, submitted, score=None, closed=False, makeup=False, start=None):
    return {
        "id": hid, "title": title, "type": "homework", "published": True, "deadline": deadline, "end_time": deadline,
        "start_time": start, "submitted": submitted, "score": score, "score_published": False, "is_closed": closed,
        "can_make_up_homework": makeup, "user_submit_count": 1 if submitted else 0, "submit_by_group": False,
        "teaching_unit_id": 401,
        "data": {"description": "<div>提交时<span style=\"font-size: 1.25em;\">前三页</span>单面打印。</div>",
                 "homework_type": "file_upload", "score_rule": "latest"},
        "uploads": [{"id": 9, "name": "作业1.pdf", "key": "99acdf", "created_by_id": 6001, "type": "document"}],
        "rubric_instance": {"id": 0, "rubric": {"created_by": {"id": 0, "name": None}}},
    }


HOMEWORK = {
    401: [homework(1, "作业1", "2025-10-26T15:59:00Z", submitted=True, score="91", closed=True),
          homework(2, "期末大作业", "2025-12-24T15:59:00Z", submitted=True, closed=True)],
    501: [homework(11, "实验1", "2026-10-12T15:59:00Z", submitted=False, closed=True),
          homework(12, "实验2", "2026-11-09T15:59:00Z", submitted=False, closed=True, makeup=True),
          homework(13, "实验3", "2026-11-20T15:59:00Z", submitted=False),
          homework(14, "实验4", "2026-12-01T15:59:00Z", submitted=False, start="2026-11-24T00:00:00Z")],
    # 老师 / 助教视角（2026-11-18 真实账号自检）：没有 submitted / score / deadline，只有全班人数
    502: [{"id": 21, "title": "实验3", "type": "homework", "published": True, "end_time": "2026-11-23T15:59:00Z",
           "start_time": None, "is_closed": False, "submitted_count": 73, "unsubmitted_count": 92, "scored_count": 0,
           "expected_submit_count": 165, "uploads": []},
          {"id": 20, "title": "实验2", "type": "homework", "published": True, "end_time": "2026-11-02T15:59:00Z",
           "start_time": None, "is_closed": True, "submitted_count": 157, "unsubmitted_count": 8, "scored_count": 157}],
}


# 2026-11-26 抓包（班级成员 / 提交名单）的结构，姓名 id 都是假的
def member(eid, uid, name, role="student"):
    return {"id": eid, "roles": [role], "aliases": [None], "data": {}, "imported_from": None, "retake_status": False,
            "seat_number": "", "user": {"id": uid, "name": name}}


ENROLLMENTS = [member(1, 6001, "李老师", "instructor"), member(2, 100001, "张三", "instructor_assistant"),
               member(10, 152001, "陈一"), member(11, 152002, "林二"), member(12, 152003, "黄小明"), member(13, 152004, "黄小明"),
               member(14, 152005, "黄明")]
SUBMISSIONS = [
    {"id": 578401, "created_by": {"id": 152001}, "created_at": "2026-11-20T09:25:17Z", "instructor_score": 84, "score": None,
     "instructor_comment": "", "is_redo": False, "is_resubmitted": False, "marked_submitted": True, "attachments_size": 14528171},
    {"id": 578402, "created_by": {"id": 152001}, "created_at": "2026-11-22T01:00:00Z", "instructor_score": None, "score": None},
    {"id": 578403, "created_by": {"id": 152003}, "created_at": "2026-11-21T08:00:00Z", "instructor_score": None, "score": None},
]


# 2026-11-26 抓包（补交日志）的结构：一条过期的（11-17 到期）、一条到 11-20 的；姓名、编号是假的
MAKEUP_LOGS = [
    {"id": 3300101, "log_type": "make_up_homework", "target_id": 21, "created_at": "2026-11-15T03:52:42Z",
     "req_json": {"closed_time": "2026-11-17T03:52:00Z", "group_ids": [], "homework_id": 21, "student_ids": [152002, 152004]},
     "data": {"comment": "实验3"}, "students": ["林二", "黄小明"], "user_name": "某助教"},
    {"id": 3300102, "log_type": "make_up_homework", "target_id": 21, "created_at": "2026-11-16T07:30:09Z",
     "req_json": {"closed_time": "2026-11-20T07:29:00Z", "group_ids": [], "homework_id": 21, "student_ids": [152004]},
     "data": {"comment": "实验3", "student_ids": [152004]}, "students": ["黄小明"], "user_name": "某助教"},
]


def lms_server(seen, *, sso_ok=True, record_logs=True):
    """未登录时接口 302 去 identity（Keycloak）→ authserver；带 CASTGC 时 authserver 签 ticket 一路跳回畅课。
    开补交不会改变提交名单（2026-11-26 实测），而是在补交日志里多一条（record_logs=False 模拟没记上）。"""
    subs = [dict(x) for x in SUBMISSIONS]
    logs = [dict(x) for x in MAKEUP_LOGS]

    def handler(req: httpx.Request):
        url = req.url
        seen.append((req.method, url.host, url.path, req.content.decode() if req.content else "", dict(url.params)))
        if url.host == "lms.szu.edu.cn":
            if url.path == "/login" and "ticket" in url.params:
                return httpx.Response(302, headers={"location": "https://lms.szu.edu.cn/user/index",
                                                    "set-cookie": "session=V2-1-test; Path=/; Secure; HttpOnly"})
            if "session=V2-1-test" not in req.headers.get("cookie", ""):
                return httpx.Response(302, headers={"location": "https://identity.szu.edu.cn/auth/realms/szu/protocol/cas/login"
                                                                "?service=https%3A//lms.szu.edu.cn/login"})
            if url.path == "/user/index":
                return httpx.Response(200, text="<html>畅课</html>")
            if url.path == "/api/my-courses":
                return httpx.Response(200, json={"courses": COURSES, "page": 1, "pages": 1, "total": len(COURSES)})
            if url.path == "/api/course/502/enrollments" and req.method == "POST":
                return httpx.Response(200, json={"enrollments": ENROLLMENTS})
            if url.path == "/api/homework/21/student-submissions":
                return httpx.Response(200, json={"submissions": subs})
            if url.path == "/api/homeworks/21/logs" and url.params.get("log_type") == "make_up_homework":
                return httpx.Response(200, json={"logs": logs})
            if url.path.endswith("/make-up-homework") and req.method == "PUT":
                body = json.loads(req.content)
                if record_logs:
                    logs.append({"id": 3300000 + len(logs), "log_type": "make_up_homework", "target_id": body["homework_id"],
                                 "created_at": "2026-11-18T13:00:00Z", "req_json": body, "students": ["（姓名）"],
                                 "data": {"comment": "实验3", "student_ids": body["student_ids"]}, "user_name": "某助教"})
                return httpx.Response(200, json={"message": "\u5df2\u6210\u529f\u8bbe\u5b9a\u8865\u4ea4\u4f5c\u4e1a"})
            if url.path.endswith("/homework-activities"):
                cid = int(url.path.split("/")[3])
                return httpx.Response(200, json={"homework_activities": HOMEWORK.get(cid, []), "page": 1, "pages": 1})
        if url.host == "identity.szu.edu.cn":
            if "broker/cas-client/endpoint" in url.path:
                return httpx.Response(302, headers={"location": "https://lms.szu.edu.cn/login?ticket=ST-lms"})
            return httpx.Response(303, headers={"location": "https://authserver.szu.edu.cn/authserver/login?service="
                                                            "https%3A%2F%2Fidentity.szu.edu.cn%2Fauth%2Frealms%2Fszu%2Fbroker%2Fcas-client%2Fendpoint"})
        if url.host == "authserver.szu.edu.cn":
            if sso_ok and "MOCK_TGC" in req.headers.get("cookie", ""):
                return httpx.Response(302, headers={"location": "https://identity.szu.edu.cn/auth/realms/szu/broker/cas-client/endpoint?ticket=ST-1"})
            return httpx.Response(200, text="<html>统一身份认证 登录</html>")
        return httpx.Response(404)

    return httpx.MockTransport(handler)


def real(tmp_path, seen, **kw):
    store = SessionStore(tmp_path / "s.json")
    mock_login(store)
    return RealCampus(CampusHttp(store, transport=lms_server(seen, **kw)))


@pytest.fixture
def at_nov18(monkeypatch):
    from szu_agent.campus import booth
    monkeypatch.setattr(booth, "beijing_now", lambda: datetime(2026, 11, 18, 21, 0))


async def test_sso_then_requests_copied_from_browser(tmp_path, at_nov18):
    seen = []
    svc = real(tmp_path, seen)
    data = await svc.lms_homework(pending_only=True)

    hosts = [s[1] for s in seen]
    assert "identity.szu.edu.cn" in hosts and "authserver.szu.edu.cn" in hosts  # 走的是统一认证，不用另外登录
    courses_posts = [s for s in seen if s[2] == "/api/my-courses"]
    assert all(s[0] == "POST" for s in courses_posts)  # 302 不能把 POST 变成 GET
    body = json.loads(courses_posts[-1][3])
    assert body["fields"] == lms.COURSE_FIELDS and body["page"] == 1
    assert body["conditions"] == {"keyword": "", "classify_type": "recently_started", "course_tab": "student_list"}
    hw = [s for s in seen if s[2].endswith("/homework-activities")]
    assert [s[2] for s in hw] == ["/api/courses/501/homework-activities"]  # 只查当前学期、学生身份的课
    assert hw[0][4] == {"conditions": '{"itemsSortBy":{"predicate":"module","reverse":false}}',
                        "page": "1", "page_size": "20", "reloadPage": "false"}

    assert data["term"] == "2026-2027第一学期"
    assert [(p["title"], p["status"]) for p in data["pending"]] == [("实验2", "可补交"), ("实验3", "待交"), ("实验4", "未开始")]
    assert data["pending"][1]["deadline"] == "2026-11-20 23:59" and data["pending"][1]["hoursLeft"] == 51.0  # UTC → 北京时间
    assert data["counts"] == {"total": 4, "submitted": 0, "pending": 3, "missed": 1, "unscored": 0}
    assert "homework" not in data["courses"][0]

    # 第二次不再走登录（session Cookie 存下来了）
    seen.clear()
    svc.http.clear_cache()
    await svc.lms_courses()
    assert {s[1] for s in seen} == {"lms.szu.edu.cn"}


async def test_course_lookup_scores_and_privacy(tmp_path, at_nov18):
    svc = real(tmp_path, [])
    data = await svc.lms_homework(course="无线网络")  # 上学期的课：不填 term 时在全部学期里找
    assert data["term"] == "2025-2026第一学期"
    items = data["courses"][0]["homework"]
    assert [(h["title"], h["status"], h["score"]) for h in items] == [("作业1", "已交", "91"), ("期末大作业", "已交", None)]
    assert items[0]["note"] == "提交时 前三页 单面打印。" and items[0]["attachments"] == ["作业1.pdf"]
    assert data["counts"]["unscored"] == 1

    courses = await svc.lms_courses(term="all")
    dumped = json.dumps(courses, ensure_ascii=False) + json.dumps(data, ensure_ascii=False)
    assert "张三" not in dumped and "王五" not in dumped and "100001" not in dumped  # 助教名单（可能是用户本人）不取
    assert "99acdf" not in dumped  # 附件的下载 key 不给
    assert courses["courses"][0]["teachers"] == ["李老师"]
    teaching = next(c for c in courses["courses"] if c["name"] == "大学计算机")
    assert teaching["role"] == "teaching" and teaching["url"] == "https://lms.szu.edu.cn/course/502/index"

    # 点名要查当老师 / 助教的课：给全班人数，不套“交没交”，也不算进 counts / pending
    ta = await svc.lms_homework(course="大学计算机")
    group = ta["courses"][0]
    assert group["role"] == "teaching" and ta["pending"] == [] and ta["counts"]["total"] == 0
    assert group["homework"] == [
        {"id": 21, "title": "实验3", "status": "进行中", "deadline": "2026-11-23 23:59",
         "submittedCount": 73, "unsubmittedCount": 92, "scoredCount": 0},
        {"id": 20, "title": "实验2", "status": "已截止", "deadline": "2026-11-02 23:59",
         "submittedCount": 157, "unsubmittedCount": 8, "scoredCount": 157}]


async def test_term_with_only_teaching_courses_says_so(tmp_path, at_nov18, monkeypatch):
    # 2026-11-18 真实账号：这学期畅课上只有一门当助教的课
    monkeypatch.setattr(lms, "normalize_course", lambda c, _orig=lms.normalize_course: {
        **_orig(c), "role": "teaching" if c["id"] in (501, 502) else "student"})
    data = await real(tmp_path, []).lms_homework(pending_only=True)
    assert data["courses"] == [] and data["pending"] == []
    assert "没有你以学生身份上的课" in data["note"] and "计算机网络、大学计算机" in data["note"]


async def test_term_selection(tmp_path, at_nov18):
    svc = real(tmp_path, [])
    assert [c["name"] for c in (await svc.lms_courses())["courses"]] == ["计算机网络", "大学计算机"]
    for spelled in ("2025-2026-1", "2025-2026第一学期", "20251"):
        assert [c["name"] for c in (await svc.lms_courses(spelled))["courses"]] == ["无线网络技术"], spelled
    missing = await svc.lms_courses("2019-2020-2")
    assert missing["courses"] == [] and "availableTerms" in missing["hint"]
    assert missing["availableTerms"] == ["2026-2027第一学期", "2025-2026第一学期"]
    with pytest.raises(CampusError) as e:
        await svc.lms_homework(course="量子力学")
    assert e.value.code == "NOT_FOUND" and e.value.details["courses"] == ["计算机网络", "大学计算机"]


async def test_expired_login_is_login_required(tmp_path):
    svc = real(tmp_path, [], sso_ok=False)
    with pytest.raises(CampusError) as e:
        await svc.lms_courses()
    assert e.value.code == "LOGIN_REQUIRED"


def test_term_key_and_status():
    assert lms.lms_term_key("2026-2027第一学期") == "20261"
    assert lms.lms_term_key("2025-2026学年 第二学期") == "20252"
    assert lms.lms_term_key("暑期") is None
    now = datetime(2026, 11, 18, 12, 0)
    h = lms.normalize_homework(homework(1, "x", "2026-11-18T03:59:00Z", submitted=False), now)  # 北京 11:59，刚过
    assert h["status"] == "已截止未交"
    with pytest.raises(CampusError):
        lms._page({"error": "x"}, "courses", "我的课程")


async def test_mock_lms_follows_today(monkeypatch, logged_in):
    from szu_agent.campus.mock import MockCampus

    monkeypatch.setenv("SZU_AGENT_MOCK_TODAY", "2027-01-05")
    data = await MockCampus(logged_in).lms_homework(pending_only=True)
    due = [p for p in data["pending"] if p["status"] == "待交"]
    assert due and all(p["deadline"] > "2027-01-05" and p["hoursLeft"] > 0 for p in due)  # 演示站一直有待交作业
    assert date.fromisoformat(data["now"][:10]) == date(2027, 1, 5)


def test_utc_minute():
    assert lms.utc_minute(datetime(2026, 11, 28, 21, 32, 45)) == "2026-11-28T13:32:00Z"
    assert lms.utc_minute(datetime(2026, 11, 29, 7, 0)) == "2026-11-28T23:00:00Z"  # 跨日


async def test_make_up_request_copied_from_browser(tmp_path):
    """2026-11-26 抓包：PUT /api/homework/900021/make-up-homework，载荷 117 字节（和浏览器一样的字段顺序）。"""
    seen = []
    svc = real(tmp_path, seen)
    msg = await lms.make_up_homework(svc.http, 900021, [152002], datetime(2026, 11, 28, 21, 32))
    assert msg == "已成功设定补交作业"
    # 还没有畅课 session 时第一次 PUT 被 302 去登录（没执行），走完单点登录后重发一次
    put = [s for s in seen if s[0] == "PUT"]
    assert put[-1][2] == "/api/homework/900021/make-up-homework"
    assert json.loads(put[-1][3]) == {"closed_time": "2026-11-28T13:32:00Z", "student_ids": [152002],
                                     "group_ids": [], "submission_ids": [], "homework_id": 900021}


async def test_make_up_without_confirmation_message_fails(tmp_path):
    def handler(req):
        return httpx.Response(200, json={"message": "作业不存在"})
    store = SessionStore(tmp_path / "s.json")
    mock_login(store)
    http = CampusHttp(store, transport=httpx.MockTransport(handler))
    with pytest.raises(CampusError) as e:
        await lms.make_up_homework(http, 1, [2], datetime(2026, 11, 28, 21, 0))
    assert e.value.code == "LMS_MAKEUP_FAILED"
    with pytest.raises(CampusError):
        await lms.make_up_homework(http, 1, [], datetime(2026, 11, 28, 21, 0))


def test_roster_and_name_matching():
    roster = lms.build_roster(ENROLLMENTS, SUBMISSIONS)
    assert [r["name"] for r in roster] == ["陈一", "林二", "黄小明", "黄小明", "黄明"]  # 老师、助教不算
    chen = roster[0]
    assert chen["submitted"] and chen["submittedAt"] == "2026-11-22 09:00"  # 交了两次取最新
    cands, selected, missing = lms.match_students(roster, ["林二", "黄小明", "陈一", "王五"])
    assert [c["id"] for c in cands] == [152002, 152003, 152004, 152001]
    assert selected == [152002]  # 同名的两个不预选；已交的陈一也不预选
    assert missing == ["王五"]
    cands, selected, _ = lms.match_students(roster, ["小明"])  # 只对上一部分：列出来让用户勾，不预选
    assert [c["id"] for c in cands] == [152003, 152004] and selected == []
    cands, selected, _ = lms.match_students(roster, ["黄明"])  # 完全一样的优先，不会带出“黄小明”
    assert [c["id"] for c in cands] == [152005] and selected == [152005]


def test_deadline_parsing_and_options():
    assert lms.parse_deadline("2026-11-28 21:30") == datetime(2026, 11, 28, 21, 30)
    assert lms.parse_deadline("2026/11/28") == datetime(2026, 11, 28, 23, 59)
    with pytest.raises(CampusError):
        lms.parse_deadline("下周五")
    opts = lms.deadline_options(datetime(2026, 11, 26, 21, 0), datetime(2026, 11, 28, 12, 0))
    assert [o["value"] for o in opts] == ["2026-11-28 12:00", "2026-11-27 23:59", "2026-11-29 23:59", "2026-12-03 23:59"]


async def test_makeup_preview_requests_and_privacy(tmp_path, at_nov18):
    seen = []
    svc = real(tmp_path, seen)
    p = await svc.lms_makeup_preview("大学计算机", "实验3", ["林二", "黄小明"], "2026-11-28 23:59")
    assert p["homeworkId"] == 21 and p["course"] == "大学计算机" and p["originalDeadline"] == "2026-11-23 23:59"
    assert [s["name"] for s in p["students"]] == ["林二", "黄小明", "黄小明"] and p["selected"] == [152002]
    assert p["deadline"] == "2026-11-28 23:59" and p["notFound"] == []
    text = json.dumps(p, ensure_ascii=False)
    assert "陈一" not in text and "黄明\"" not in text  # 用户没点名的学生不交给模型
    assert not [x for x in seen if x[0] == "PUT"]  # 预览绝不提交
    [enroll] = [x for x in seen if x[2] == "/api/course/502/enrollments"]
    assert enroll[0] == "POST" and json.loads(enroll[3]) == {"fields": "id,user(id,name),roles"}  # 不请求学号、邮箱
    [subs] = [x for x in seen if x[2] == "/api/homework/21/student-submissions"]
    assert subs[0] == "GET" and subs[4] == {"need_uploads_size": "true"}


async def test_makeup_only_for_teaching_courses(tmp_path, at_nov18):
    svc = real(tmp_path, [])
    with pytest.raises(CampusError) as e:
        await svc.lms_makeup_preview("计算机网络", "实验1", ["林二"])
    assert e.value.code == "PERMISSION_DENIED"
    with pytest.raises(CampusError) as e:
        await svc.lms_makeup_preview("大学计算机", "实验", ["林二"])  # 实验2、实验3 都对得上
    assert e.value.code == "AMBIGUOUS"
    with pytest.raises(CampusError) as e:
        await svc.lms_makeup_preview("大学计算机", "实验3", ["王五"])
    assert e.value.code == "NOT_FOUND"
    with pytest.raises(CampusError) as e:
        await svc.lms_makeup_preview("大学计算机", "实验3", ["林二"], "2026-11-01 12:00")
    assert e.value.code == "BAD_DATE"


async def test_makeup_tools_token_flow(logged_in):
    from .test_mcp_server import mcp_client

    async with mcp_client(logged_in) as call:
        pre = await call("lms_makeup_preview", course="大学计算机", homework="实验3", students=["李四", "张伟"])
        token, p = pre["data"]["confirmationToken"], pre["data"]["preview"]
        assert [s["name"] for s in p["students"]] == ["李四", "张伟", "张伟"] and p["selected"] == [150002]
        # 不在预览名单里的学生被丢掉
        bad = await call("lms_makeup_confirm", confirmation_token=token, student_ids=[150001])
        assert bad["error"]["code"] == "LMS_MAKEUP_NOTHING_SELECTED"
        token = (await call("lms_makeup_preview", course="大学计算机", homework="实验3", students=["李四", "张伟"]))["data"]["confirmationToken"]
        done = await call("lms_makeup_confirm", confirmation_token=token, student_ids=[150002, 150006], deadline="1999-01-01 00:00")
        assert done["ok"] and done["data"]["students"] == ["李四", "张伟"]
        assert done["data"]["deadline"] == p["deadline"]  # 不在选项里的截止时间不接受，用预选的
        again = await call("lms_makeup_confirm", confirmation_token=token)
        assert again["error"]["code"] == "TOKEN_INVALID"


async def test_check_lms_roster_prints_counts_not_names(tmp_path, monkeypatch):
    from szu_agent import selfcheck

    seen = []
    store = SessionStore(tmp_path / "s.json")
    mock_login(store)
    monkeypatch.setattr(selfcheck, "SessionStore", lambda: store)
    monkeypatch.setattr(selfcheck, "CampusHttp", lambda st, **kw: CampusHttp(st, transport=lms_server(seen)))
    lines = []
    await selfcheck.check_lms(out=lines.append)
    text = "\n".join(lines)
    assert "[enrollments] 精简 fields 7 人，浏览器 fields 7 人，成员一致 ✓" in text
    assert "作业 1：时间字段 {'end_time': '11-23 23:59'}" in text and "名单里学生 5 人，标为已交 2" in text
    assert not any(n in text for n in ("陈一", "林二", "黄小明", "李老师", "张三"))


async def test_homework_roster_unsubmitted(tmp_path, at_nov18):
    seen = []
    svc = real(tmp_path, seen)
    r = await svc.lms_homework_roster("大学计算机", "实验3")
    assert r["counts"] == {"students": 5, "submitted": 2, "unsubmitted": 3, "makeupRequested": 1, "late": 0}
    # 林二的补交 11-17 已过期 → 未交；第二个黄小明开到 11-20 → 要求补交
    assert r["students"] == [{"name": "林二", "status": "未交"},
                             {"name": "黄小明", "status": "要求补交", "makeupUntil": "2026-11-20 15:29"},
                             {"name": "黄明", "status": "未交"}]
    assert "某助教" not in json.dumps(r, ensure_ascii=False)  # 日志里的操作人姓名不取
    done = await svc.lms_homework_roster("大学计算机", "实验3", "已交")
    assert done["students"] == [{"name": "陈一", "status": "已交", "submittedAt": "2026-11-22 09:00"},
                                {"name": "黄小明", "status": "已交", "submittedAt": "2026-11-21 16:00"}]
    assert "152001" not in json.dumps(done)  # 畅课内部编号不给模型
    with pytest.raises(CampusError) as e:
        await svc.lms_homework_roster("计算机网络", "实验1")
    assert e.value.code == "PERMISSION_DENIED"
    assert not [x for x in seen if x[0] == "PUT"]


async def test_homework_roster_tool_in_demo(logged_in):
    from .test_mcp_server import mcp_client

    async with mcp_client(logged_in) as call:
        r = await call("lms_homework_roster", course="大学计算机", homework="实验3")
        assert r["ok"] and [s["name"] for s in r["data"]["students"]] == ["李四", "赵六", "张伟", "张伟", "林小荔"]
        assert (await call("lms_homework_roster", course="大学计算机", homework="实验3", status="全部"))["data"]["counts"]["students"] == 8


def test_marked_submitted_false_is_not_submitted():
    """marked_submitted=false 不算交了（true 的条数 = 学校 submitted_count）。它不是“要求补交”：
    2026-11-26 给 8 人开补交后页面“要求补交”10 人，提交名单里 false 仍是 3 条。"""
    subs = SUBMISSIONS + [{"id": 9, "created_by": {"id": 152002}, "created_at": "2026-11-22T15:43:00Z", "marked_submitted": False}]
    roster = {r["id"]: r for r in lms.build_roster(ENROLLMENTS, subs)}
    assert roster[152002]["status"] == "未交" and not roster[152002]["submitted"] and roster[152002]["submittedAt"] is None
    assert roster[152001]["status"] == "已交" and roster[152004]["status"] == "未交"


def test_makeup_windows_latest_operation_wins():
    logs = MAKEUP_LOGS + [{"log_type": "make_up_homework", "created_at": "2026-11-17T00:00:00Z",
                           "req_json": {"closed_time": "2026-11-19T00:00:00Z", "student_ids": [152004]}},
                          {"log_type": "something_else", "created_at": "2026-11-18T00:00:00Z",
                           "req_json": {"closed_time": "2030-01-01T00:00:00Z", "student_ids": [152004]}}]
    w = lms.makeup_windows(logs)
    assert w == {152002: datetime(2026, 11, 17, 11, 52), 152004: datetime(2026, 11, 19, 8, 0)}


async def test_makeup_verified_by_makeup_logs(tmp_path, at_nov18):
    svc = real(tmp_path, [])
    assert await svc.lms_makeup_submit(21, [152002], "2026-11-28 23:59") == {"message": "已成功设定补交作业", "unverifiedIds": []}
    r = await svc.lms_homework_roster("大学计算机", "实验3", "要求补交")
    assert [(x["name"], x["makeupUntil"]) for x in r["students"]] == [("林二", "2026-11-28 23:59"), ("黄小明", "2026-11-20 15:29")]
    store = SessionStore(tmp_path / "s2.json")
    mock_login(store)
    quiet = RealCampus(CampusHttp(store, transport=lms_server([], record_logs=False)))
    assert (await quiet.lms_makeup_submit(21, [152005], "2026-11-28 23:59"))["unverifiedIds"] == [152005]


def test_late_submission_is_buke():
    """2026-11-26 真实作业：截止后交的 20 条 = 页面筛选“补交”20 人（is_resubmitted 只有 7 条，对不上）。"""
    deadline = datetime(2026, 11, 22, 23, 59)
    subs = [{"id": 1, "created_by": {"id": 152001}, "created_at": "2026-11-22T15:59:30Z", "marked_submitted": True, "is_resubmitted": False},
            {"id": 2, "created_by": {"id": 152002}, "created_at": "2026-11-22T15:58:00Z", "marked_submitted": True, "is_resubmitted": True},
            {"id": 3, "created_by": {"id": 152003}, "created_at": "2026-11-26T03:00:00Z", "marked_submitted": False}]
    status = {r["id"]: r["status"] for r in lms.build_roster(ENROLLMENTS, subs, deadline)}
    assert status == {152001: "补交", 152002: "已交", 152003: "未交", 152004: "未交", 152005: "未交"}  # 晚 30 秒也算补交
    assert {r["id"]: r["status"] for r in lms.build_roster(ENROLLMENTS, subs)}[152001] == "已交"  # 不知道截止时间就不分
    roster = lms.build_roster(ENROLLMENTS, subs, deadline)
    assert [r["id"] for r in roster if lms.ROSTER_FILTER["已交"](r)] == [152001, 152002]  # 已交含补交
    assert [r["id"] for r in roster if lms.ROSTER_FILTER["补交"](r)] == [152001]
