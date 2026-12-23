"""Automatic QR login & zero-click course agent discovery via Playwright.

Main flow (zero clicks after QR login):
  1. Opens system-installed Microsoft Edge (or Chrome) to https://www.yuketang.cn/
  2. Polls context cookies once the user scans the QR code to log in
  3. Calls GET /v2/api/web/courses/list?identity=2 to auto-discover ALL courses
     with an AI agent (agent_id + classroom_id + university_id)
  4. Resolves (or creates) capability_id & conversation_id for each course agent
  5. Saves all agents into %APPDATA%\\Yuketang2API\\config.json and closes browser

Fallback flow (if 0 courses expose agent_id in courses/list):
  - Listens for POST send-message-stream and extracts IDs from body["messageInfo"]
    (the real browser payload layout), Referer/page URL query string, and cookies.
"""

from __future__ import annotations

import asyncio
import json
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import parse_qs, urlparse

import httpx
from playwright.async_api import async_playwright

from app_config import YKT_BASE_ORIGIN, save_agents_capture, save_auth_capture

YKT_HOME = f"{YKT_BASE_ORIGIN}/"
COURSES_LIST_URL = f"{YKT_BASE_ORIGIN}/v2/api/web/courses/list?identity=2"
CONVERSATION_URL = f"{YKT_BASE_ORIGIN}/c27/online_courseware/capability-conversation/"
TARGET_PATH = "capability-conversation/send-message-stream"

DEFAULT_USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36 Edg/131.0.0.0"
)

ALLOWED_HEADER_KEYS = {
    "accept",
    "accept-language",
    "content-type",
    "origin",
    "referer",
    "user-agent",
    "x-csrftoken",
    "xt-agent",
    "university-id",
    "uv-id",
    "xtbz",
    "sec-ch-ua",
    "sec-ch-ua-mobile",
    "sec-ch-ua-platform",
    "sec-fetch-dest",
    "sec-fetch-mode",
    "sec-fetch-site",
}

CANONICAL_HEADER_NAMES = {
    "accept": "Accept",
    "accept-language": "Accept-Language",
    "content-type": "Content-Type",
    "origin": "Origin",
    "referer": "Referer",
    "user-agent": "User-Agent",
    "x-csrftoken": "X-CSRFToken",
    "xt-agent": "Xt-Agent",
    "university-id": "university-id",
    "uv-id": "uv-id",
    "xtbz": "xtbz",
    "sec-ch-ua": "sec-ch-ua",
    "sec-ch-ua-mobile": "sec-ch-ua-mobile",
    "sec-ch-ua-platform": "sec-ch-ua-platform",
    "sec-fetch-dest": "Sec-Fetch-Dest",
    "sec-fetch-mode": "Sec-Fetch-Mode",
    "sec-fetch-site": "Sec-Fetch-Site",
}


def _parse_cookie_string(cookie_str: str) -> Dict[str, str]:
    parsed: Dict[str, str] = {}
    for part in (cookie_str or "").split(";"):
        if "=" in part:
            k, v = part.strip().split("=", 1)
            k = k.strip()
            if k:
                parsed[k] = v.strip()
    return parsed


def _serialize_cookie_dict(cookie_map: Dict[str, str]) -> str:
    return "; ".join(f"{k}={v}" for k, v in cookie_map.items() if k and v is not None)


def _cookies_list_to_dict(cookies: List[Dict[str, Any]]) -> Dict[str, str]:
    result: Dict[str, str] = {}
    for c in cookies or []:
        name = c.get("name")
        value = c.get("value")
        if name and value is not None:
            result[str(name)] = str(value)
    return result


def build_headers_from_cookies(
    cookies: List[Dict[str, Any]],
    user_agent: str = "",
    extra_headers: Optional[Dict[str, str]] = None,
) -> Dict[str, str]:
    """Construct clean Yuketang API headers from Playwright cookie list."""
    cookie_map = _cookies_list_to_dict(cookies)
    cookie_str = _serialize_cookie_dict(cookie_map)

    headers: Dict[str, str] = {
        "Accept": "application/json, text/plain, */*",
        "Content-Type": "application/json;charset=UTF-8",
        "Origin": YKT_BASE_ORIGIN,
        "Referer": f"{YKT_BASE_ORIGIN}/v2/web/index",
        "User-Agent": user_agent or DEFAULT_USER_AGENT,
        "Xt-Agent": "web",
        "xtbz": cookie_map.get("xtbz") or "ykt",
    }

    if extra_headers:
        for k, v in extra_headers.items():
            lk = k.lower()
            if lk in ALLOWED_HEADER_KEYS and v:
                headers[CANONICAL_HEADER_NAMES.get(lk, k)] = v

    csrf = cookie_map.get("csrftoken", "")
    if csrf and not headers.get("X-CSRFToken"):
        headers["X-CSRFToken"] = csrf

    univ = (
        headers.get("university-id")
        or headers.get("uv-id")
        or cookie_map.get("university_id")
        or cookie_map.get("uv_id")
        or ""
    )
    if univ:
        headers["university-id"] = str(univ)
        headers["uv-id"] = str(univ)

    if cookie_str:
        headers["Cookie"] = cookie_str
    elif extra_headers:
        for k, v in extra_headers.items():
            if k.lower() == "cookie" and v:
                headers["Cookie"] = v
                break

    return headers


def augment_headers_for_course(
    base_headers: Dict[str, str],
    university_id: str,
    classroom_id: str,
) -> Dict[str, str]:
    """Return a copy of headers enriched with per-course university_id and classroom_id."""
    headers = dict(base_headers)
    uid = str(university_id or "").strip()
    cid = str(classroom_id or "").strip()

    cookie_key = next((k for k in headers if k.lower() == "cookie"), "Cookie")
    cookie_map = _parse_cookie_string(headers.get(cookie_key, ""))

    if uid:
        headers["university-id"] = uid
        headers["uv-id"] = uid
        cookie_map["university_id"] = uid
        cookie_map["uv_id"] = uid
    if cid:
        cookie_map["classroom_id"] = cid
        cookie_map["classroomId"] = cid

    if cookie_map:
        headers[cookie_key] = _serialize_cookie_dict(cookie_map)
    return headers


def _first_non_empty(*values: Any) -> str:
    for v in values:
        if v is None:
            continue
        s = str(v).strip()
        if s and s.lower() not in ("none", "null", "0"):
            return s
    return ""


def _parse_url_query(url: str) -> Dict[str, str]:
    if not url:
        return {}
    try:
        qs = parse_qs(urlparse(url).query)
        return {k: v[0] for k, v in qs.items() if v}
    except Exception:
        return {}


def extract_ids_from_intercepted_request(
    post_data: str,
    raw_headers: Dict[str, str],
    cookies: List[Dict[str, Any]],
    page_url: str = "",
) -> Tuple[str, str, Any, List[str]]:
    """Extract (agent_id, classroom_id, conversation_id, missing_fields) from a real request.

    Fixes v1.0.0 bug where classroom_id was read only from top-level body["ext"],
    even though Yuketang's real browser frontend puts classroom_id inside
    body["messageInfo"] (and in Referer query params / cookies) with NO top-level ext.
    """
    body: Dict[str, Any] = {}
    if post_data:
        try:
            parsed = json.loads(post_data)
            if isinstance(parsed, dict):
                body = parsed
        except Exception:
            body = {}

    msg_info = body.get("messageInfo") if isinstance(body.get("messageInfo"), dict) else {}
    top_ext = body.get("ext") if isinstance(body.get("ext"), dict) else {}
    msg_ext = msg_info.get("ext") if isinstance(msg_info.get("ext"), dict) else {}
    msg_ext_report = msg_ext.get("report") if isinstance(msg_ext.get("report"), dict) else {}
    top_ext_report = top_ext.get("report") if isinstance(top_ext.get("report"), dict) else {}

    lower_headers = {k.lower(): v for k, v in (raw_headers or {}).items()}
    referer_q = _parse_url_query(str(lower_headers.get("referer", "")))
    page_q = _parse_url_query(page_url)
    cookie_map = _cookies_list_to_dict(cookies)
    if not cookie_map and lower_headers.get("cookie"):
        cookie_map = _parse_cookie_string(str(lower_headers["cookie"]))

    agent_id = _first_non_empty(
        msg_info.get("agentId"),
        msg_info.get("agent_id"),
        body.get("agentId"),
        body.get("agent_id"),
        referer_q.get("agentId"),
        referer_q.get("agent_id"),
        referer_q.get("aid"),
        page_q.get("agentId"),
        page_q.get("agent_id"),
        page_q.get("aid"),
    )

    classroom_id = _first_non_empty(
        msg_info.get("classroom_id"),
        msg_info.get("classroomId"),
        msg_ext_report.get("classroom_id"),
        msg_ext.get("classroom_id"),
        top_ext.get("classroom_id"),
        top_ext_report.get("classroom_id"),
        referer_q.get("classroomId"),
        referer_q.get("classroom_id"),
        referer_q.get("entity_id"),
        page_q.get("classroomId"),
        page_q.get("classroom_id"),
        page_q.get("entity_id"),
        cookie_map.get("classroom_id"),
        cookie_map.get("classroomId"),
    )

    conversation_id = body.get("conversationId")
    if conversation_id is None:
        conversation_id = msg_info.get("conversationId")

    has_cookie = bool(cookie_map) or bool(lower_headers.get("cookie"))
    missing: List[str] = []
    if not agent_id:
        missing.append("agent_id")
    if not classroom_id:
        missing.append("classroom_id")
    if not has_cookie:
        missing.append("Cookie")

    return agent_id, classroom_id, conversation_id, missing


def _pick_capability_item(items: List[Dict[str, Any]]) -> Optional[Dict[str, Any]]:
    if not items:
        return None
    for preferred_cat in (1, 11):
        for item in items:
            if isinstance(item, dict) and item.get("category") == preferred_cat:
                return item
    return items[0] if isinstance(items[0], dict) else None


def _pick_conversation_id(results: List[Dict[str, Any]]) -> Any:
    if not results:
        return None
    for item in results:
        if isinstance(item, dict) and item.get("is_main") and item.get("status", 0) == 0:
            return item.get("id")
    for item in results:
        if isinstance(item, dict) and item.get("is_main"):
            return item.get("id")
    first = results[0]
    return first.get("id") if isinstance(first, dict) else None


async def resolve_or_create_conversation(
    client: httpx.AsyncClient,
    headers: Dict[str, str],
    agent_id: str,
    classroom_id: str,
) -> Tuple[Any, Any]:
    """Resolve (capability_id, conversation_id) for a course agent, creating one if absent."""
    aid = str(agent_id).strip()
    cid = str(classroom_id).strip()
    cap_url = f"{YKT_BASE_ORIGIN}/c27/online_courseware/ykt/agent/{aid}/capability/"

    cap_item: Optional[Dict[str, Any]] = None
    r_cap = await client.get(cap_url, params={"id": aid, "category": 1}, headers=headers)
    if r_cap.status_code == 200:
        d_cap = r_cap.json()
        cap_list = d_cap.get("data") if isinstance(d_cap, dict) else None
        if isinstance(cap_list, list) and cap_list:
            cap_item = cap_list[0]

    if cap_item is None:
        r_cap_all = await client.get(cap_url, params={"id": aid}, headers=headers)
        if r_cap_all.status_code == 200:
            d_cap_all = r_cap_all.json()
            cap_list_all = d_cap_all.get("data") if isinstance(d_cap_all, dict) else None
            if isinstance(cap_list_all, list) and cap_list_all:
                cap_item = _pick_capability_item(cap_list_all)

    if not cap_item:
        return None, None

    capability_id = cap_item.get("capability_id") or cap_item.get("id")
    if capability_id is None:
        return None, None

    r_sess = await client.get(
        CONVERSATION_URL,
        params={
            "capability_id": capability_id,
            "entity_id": cid,
            "entity_type": 1,
            "classroom_id": cid,
            "source_id": 0,
            "agent_id": aid,
        },
        headers=headers,
    )
    if r_sess.status_code == 200:
        d_sess = r_sess.json()
        results = ((d_sess.get("data") or {}).get("results")) if isinstance(d_sess, dict) else None
        if isinstance(results, list) and results:
            conv_id = _pick_conversation_id(results)
            if conv_id is not None:
                return capability_id, conv_id

    # Brand-new user with no existing conversation yet: create one automatically
    create_payload = {
        "capability_id": capability_id,
        "entity_id": int(cid) if cid.isdigit() else cid,
        "entity_type": 1,
        "type": 1,
        "classroom_id": int(cid) if cid.isdigit() else cid,
        "source_id": 0,
        "agent_id": int(aid) if aid.isdigit() else aid,
    }
    r_create = await client.post(CONVERSATION_URL, headers=headers, json=create_payload)
    if r_create.status_code == 200:
        d_create = r_create.json()
        conv_data = d_create.get("data") if isinstance(d_create, dict) else None
        if isinstance(conv_data, dict) and conv_data.get("id") is not None:
            return capability_id, conv_data.get("id")

    return capability_id, None


async def discover_agents_with_headers(
    base_headers: Dict[str, str],
    on_status: Optional[Callable[[str], None]] = None,
) -> Optional[List[Dict[str, Any]]]:
    """Query courses/list?identity=2 and resolve all AI-enabled course agents.

    Returns:
      - None: not logged in yet (HTTP != 200 or invalid errcode / structure)
      - []:   logged in successfully, but 0 courses have agent_id
      - list: non-empty list of resolved course agent dicts
    """

    def log(msg: str) -> None:
        if on_status:
            on_status(msg)

    async with httpx.AsyncClient(timeout=httpx.Timeout(20.0, connect=10.0)) as client:
        try:
            resp = await client.get(COURSES_LIST_URL, headers=base_headers)
        except Exception:
            return None

        if resp.status_code != 200:
            return None

        try:
            data = resp.json()
        except Exception:
            return None

        if not isinstance(data, dict):
            return None
        if data.get("errcode") not in (0, None):
            return None
        inner = data.get("data")
        courses = inner.get("list") if isinstance(inner, dict) else None
        if not isinstance(courses, list):
            return None

        matched = [
            item
            for item in courses
            if isinstance(item, dict) and item.get("agent_id") and item.get("classroom_id")
        ]
        if not matched:
            return []

        log(f"已检测到登录成功，在 {len(courses)} 门课程中发现 {len(matched)} 门已开通 AI 学伴，正在自动桥接...")
        agents: List[Dict[str, Any]] = []
        for item in matched:
            aid = str(item["agent_id"]).strip()
            cid = str(item["classroom_id"]).strip()
            course_dict = item.get("course") if isinstance(item.get("course"), dict) else {}
            course_name = str(
                course_dict.get("name") or item.get("name") or f"课程-{cid}"
            ).strip()
            class_name = str(item.get("name") or "").strip()
            university_id = str(course_dict.get("university_id") or "").strip()
            university_name = str(course_dict.get("university_name") or "").strip()

            course_headers = augment_headers_for_course(base_headers, university_id, cid)
            capability_id: Any = None
            conversation_id: Any = None
            try:
                capability_id, conversation_id = await resolve_or_create_conversation(
                    client, course_headers, aid, cid
                )
            except Exception as exc:
                log(f"课程「{course_name}」获取会话 ID 失败（后续调用时会自动重试）: {exc}")

            agents.append(
                {
                    "agent_id": aid,
                    "classroom_id": cid,
                    "capability_id": capability_id,
                    "conversation_id": conversation_id,
                    "course_name": course_name,
                    "class_name": class_name,
                    "university_id": university_id,
                    "university_name": university_name,
                }
            )
            log(
                f"  - 导入课程「{course_name}」 | agent_id={aid} | classroom_id={cid}"
                f" | conversation_id={conversation_id if conversation_id is not None else '待创建'}"
            )

        return agents


async def _launch_browser(p):
    """Launch system Edge first, then Chrome, then Playwright Chromium."""
    errors = []
    for channel, label in [("msedge", "Microsoft Edge"), ("chrome", "Google Chrome")]:
        try:
            browser = await p.chromium.launch(
                channel=channel,
                headless=False,
                args=["--disable-blink-features=AutomationControlled"],
            )
            return browser, label
        except Exception as exc:
            errors.append(f"{label}: {exc}")
    try:
        browser = await p.chromium.launch(headless=False)
        return browser, "Chromium"
    except Exception as exc:
        errors.append(f"Chromium: {exc}")
        raise RuntimeError(
            "未检测到可用的浏览器（Edge/Chrome/Chromium）。\n" + "\n".join(errors)
        )


async def capture_login_async(
    on_status: Optional[Callable[[str], None]] = None,
    timeout_sec: int = 300,
) -> Dict[str, Any]:
    """Open Yuketang, wait for QR login, auto-discover all course agents, and save config."""

    def log(msg: str) -> None:
        if on_status:
            on_status(msg)

    captured_event = asyncio.Event()
    browser_closed = asyncio.Event()
    result_holder: Dict[str, Any] = {}
    fallback_notice_shown = False

    log("正在启动浏览器...")
    async with async_playwright() as p:
        browser, browser_name = await _launch_browser(p)
        log(
            f"已打开 {browser_name}，请直接微信扫码登录雨课堂"
            "（扫码成功后将自动导入全部课程 AI 学伴，无需手动点开对话页，也无需发消息）..."
        )

        context = await browser.new_context(viewport={"width": 1280, "height": 820})
        page = await context.new_page()
        browser.on("disconnected", lambda: browser_closed.set())

        user_agent = DEFAULT_USER_AGENT

        async def handle_request(request):
            if captured_event.is_set():
                return
            if request.method.upper() != "POST" or TARGET_PATH not in request.url:
                return
            try:
                post_data = request.post_data or ""
                raw_headers = await request.all_headers()
                cookies = await context.cookies(YKT_BASE_ORIGIN)

                agent_id, classroom_id, conversation_id, missing = (
                    extract_ids_from_intercepted_request(
                        post_data=post_data,
                        raw_headers=raw_headers,
                        cookies=cookies,
                        page_url=page.url or "",
                    )
                )
                if missing:
                    log(
                        f"捕获到对话请求，但缺少关键字段: {', '.join(missing)}，"
                        "请再发送一条消息重试..."
                    )
                    return

                headers = build_headers_from_cookies(
                    cookies=cookies,
                    user_agent=user_agent,
                    extra_headers=raw_headers,
                )
                headers = augment_headers_for_course(
                    headers,
                    university_id=headers.get("university-id", ""),
                    classroom_id=classroom_id,
                )

                cfg = save_auth_capture(
                    headers=headers,
                    agent_id=agent_id,
                    classroom_id=classroom_id,
                    conversation_id=conversation_id,
                    university_id=headers.get("university-id", ""),
                )
                result_holder["cfg"] = cfg
                log(
                    f"兜底抓包成功！学校ID={headers.get('university-id') or '未知'} | "
                    f"课程ID={classroom_id} | 智能体ID={agent_id} | "
                    f"会话ID={conversation_id if conversation_id is not None else '无'}"
                )
                captured_event.set()
            except Exception as exc:
                log(f"解析请求时出错（继续监听中）: {exc}")

        def on_request(request):
            asyncio.create_task(handle_request(request))

        context.on("request", on_request)

        try:
            await page.goto(YKT_HOME, wait_until="domcontentloaded", timeout=30000)
        except Exception as exc:
            log(f"打开页面较慢，可直接在浏览器地址栏访问 {YKT_HOME}（{exc}）")

        try:
            ua = await page.evaluate("() => navigator.userAgent")
            if isinstance(ua, str) and ua.strip():
                user_agent = ua.strip()
        except Exception:
            pass

        initial_cookies = await context.cookies(YKT_BASE_ORIGIN)
        initial_sessionid = _cookies_list_to_dict(initial_cookies).get("sessionid", "")

        async def poll_login_loop() -> None:
            nonlocal fallback_notice_shown
            start_ts = time.monotonic()
            last_probe_ts = 0.0
            stop_polling_courses = False

            while not captured_event.is_set() and not browser_closed.is_set():
                await asyncio.sleep(1.5)
                if captured_event.is_set() or browser_closed.is_set() or stop_polling_courses:
                    continue
                try:
                    cookies = await context.cookies(YKT_BASE_ORIGIN)
                except Exception:
                    continue

                cookie_map = _cookies_list_to_dict(cookies)
                sessionid = cookie_map.get("sessionid", "")
                if not sessionid:
                    continue

                now = time.monotonic()
                elapsed = now - start_ts
                current_url = page.url or ""
                should_probe = (
                    (sessionid != initial_sessionid)
                    or ("/v2/web" in current_url)
                    or (elapsed >= 4.0 and now - last_probe_ts >= 3.0)
                )
                if not should_probe:
                    continue

                last_probe_ts = now
                base_headers = build_headers_from_cookies(
                    cookies=cookies,
                    user_agent=user_agent,
                )
                agents = await discover_agents_with_headers(base_headers, on_status=log)
                if agents is None:
                    continue

                if len(agents) > 0:
                    if captured_event.is_set():
                        return
                    primary_univ = str(agents[0].get("university_id") or "")
                    save_headers = augment_headers_for_course(
                        base_headers,
                        university_id=primary_univ,
                        classroom_id=agents[0]["classroom_id"],
                    )
                    cfg = save_agents_capture(
                        headers=save_headers,
                        agents=agents,
                        university_id=primary_univ,
                    )
                    result_holder["cfg"] = cfg
                    names = "、".join(
                        f"{a['course_name']}(ykt-agent-{a['agent_id']})" for a in agents
                    )
                    log(f"自动桥接成功！共导入 {len(agents)} 门课程智能体：{names}")
                    captured_event.set()
                    return

                # Logged in successfully, but 0 courses have agent_id in courses/list
                stop_polling_courses = True
                if not fallback_notice_shown:
                    fallback_notice_shown = True
                    log(
                        "已检测到登录成功，但课程列表中未发现自动开通的 AI 学伴；"
                        "请手动点开任意 AI 智能体发送一条消息以完成兜底绑定..."
                    )

        poll_task = asyncio.create_task(poll_login_loop())
        capture_task = asyncio.create_task(captured_event.wait())
        close_task = asyncio.create_task(browser_closed.wait())

        done, pending = await asyncio.wait(
            [capture_task, close_task],
            timeout=timeout_sec,
            return_when=asyncio.FIRST_COMPLETED,
        )
        poll_task.cancel()
        for task in pending:
            task.cancel()

        if captured_event.is_set():
            await asyncio.sleep(0.5)

        try:
            await browser.close()
        except Exception:
            pass

        if not captured_event.is_set():
            if browser_closed.is_set():
                raise RuntimeError("浏览器已关闭，尚未完成雨课堂登录绑定。")
            raise TimeoutError(f"等待超时（{timeout_sec} 秒），尚未完成雨课堂登录绑定。")

    return result_holder["cfg"]


def capture_login(
    on_status: Optional[Callable[[str], None]] = None,
    timeout_sec: int = 300,
) -> Dict[str, Any]:
    return asyncio.run(capture_login_async(on_status=on_status, timeout_sec=timeout_sec))
