"""OpenAI-compatible FastAPI proxy for Yuketang AI courseware conversations.

v1.2.0 features:
  - Dynamic credentials & multi-course routing from %APPDATA%\\Yuketang2API\\config.json
  - Real browser payload layout (no top-level ext; classroom_id inside messageInfo)
  - Full OpenAI function/tool-calling bridge via tool_bridge.py (injects compact tool
    schemas, holds back partial DSML/<tool_call> tags during SSE streaming, and emits
    standard OpenAI `delta.tool_calls` with `finish_reason: "tool_calls"`)
  - Dedicated temporary API sessions with incremental delta forwarding (keeps the
    user's web is_main chat history untouched and cuts multi-step token usage ~5x)
  - Markdown image syntax escaping & upstream JSONL error surfacing
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
import uuid
from datetime import date
from typing import Any, Callable, Dict, List, Optional, Tuple

import httpx
from fastapi import FastAPI, Header, HTTPException
from fastapi.responses import StreamingResponse
from pydantic import BaseModel

from app_config import (
    APP_VERSION,
    YKT_BASE_ORIGIN,
    YKT_STREAM_URL,
    build_model_map,
    get_agents_list,
    is_auth_ready,
    load_config,
    update_agent_conversation,
)
from auto_login import (
    CONVERSATION_URL,
    augment_headers_for_course,
    resolve_or_create_conversation,
)
from tool_bridge import (
    format_tools_prompt,
    normalize_tool_schemas,
    parse_tool_calls,
    split_safe_stream_prefix,
)

app = FastAPI(title="Yuketang OpenAI-Compatible Proxy", version=APP_VERSION)

_lock = asyncio.Lock()
_last_call_ts = 0.0
_quota_state: Dict[str, Any] = {"day": date.today(), "count": 0}
_api_sessions: Dict[str, Dict[str, Any]] = {}
_log_callback: Optional[Callable[[str], None]] = None

_ROTATE_TOKEN_THRESHOLD = 85_000
_MD_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\(([^\)]*)\)")


def set_log_callback(cb: Optional[Callable[[str], None]]) -> None:
    global _log_callback
    _log_callback = cb


def _emit(msg: str) -> None:
    if _log_callback:
        try:
            _log_callback(msg)
        except Exception:
            pass


def get_today_usage() -> int:
    today = date.today()
    if _quota_state["day"] != today:
        _quota_state["day"] = today
        _quota_state["count"] = 0
    return int(_quota_state["count"])


class Message(BaseModel):
    role: str
    content: Any = None
    tool_calls: Optional[List[Dict[str, Any]]] = None
    tool_call_id: Optional[str] = None
    name: Optional[str] = None


class ChatRequest(BaseModel):
    model: str = ""
    messages: List[Message]
    stream: bool = False
    tools: Optional[List[Dict[str, Any]]] = None
    tool_choice: Optional[Any] = None


def _check_auth(authorization: Optional[str], api_key: str) -> None:
    if api_key and authorization != f"Bearer {api_key}":
        raise HTTPException(status_code=401, detail="Invalid local API key")


def _check_and_consume_quota(daily_limit: int) -> None:
    today = date.today()
    if _quota_state["day"] != today:
        _quota_state["day"] = today
        _quota_state["count"] = 0
    if daily_limit > 0 and _quota_state["count"] >= daily_limit:
        raise HTTPException(
            status_code=429,
            detail=f"已触发本地单日熔断上限 ({daily_limit} 次)",
        )
    _quota_state["count"] += 1


def _sanitize_for_yuketang(text: str) -> str:
    # Prevent Yuketang backend from parsing Markdown image syntax in text/system prompts
    # as multimodal image inputs (which crashes Zhipu GLM with code 1210 on example paths).
    return _MD_IMAGE_RE.sub(r"[image:\1](\2)", text)


def _extract_upstream_error(data: Dict[str, Any]) -> Optional[str]:
    if data.get("success") is False or (
        data.get("code") not in (None, 0)
        and not data.get("content")
        and not data.get("reasoning_content")
    ):
        return str(data.get("msg") or data.get("message") or json.dumps(data, ensure_ascii=False))
    return None


def _to_text(c: Any) -> str:
    if c is None:
        return ""
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        parts: List[str] = []
        for p in c:
            if isinstance(p, dict) and (
                p.get("type") in ("text", "input_text") or "text" in p
            ):
                t = p.get("text", "")
                if t is not None:
                    parts.append(str(t))
        return "\n".join(parts)
    return str(c)


def _is_reminder_text(text: str) -> bool:
    stripped = text.lstrip()
    return stripped.startswith("<system-reminder>") or stripped.startswith("[model changed:")


def _msg_sig(m: Message) -> str:
    return f"{m.role}:{_to_text(m.content)[:500]}:{len(m.tool_calls or [])}"


def _compute_prefix_hash(messages: List[Message]) -> str:
    raw = "\n".join(_msg_sig(m) for m in messages)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _extract_prompt(messages: List[Message]) -> str:
    """Simple single-shot prompt extractor (retained for unit test compatibility)."""
    system_parts = [
        t for m in messages if m.role in ("system", "developer") and (t := _to_text(m.content).strip())
    ]

    last_assistant_idx = -1
    for i, m in enumerate(messages):
        if m.role == "assistant":
            last_assistant_idx = i
    tail_msgs = messages[last_assistant_idx + 1 :] if last_assistant_idx >= 0 else messages

    raw_user_parts: List[str] = []
    for m in tail_msgs:
        if m.role == "user":
            t = _to_text(m.content).strip()
            if t:
                raw_user_parts.append(t)
        elif m.role == "tool":
            t = _to_text(m.content).strip()
            if t:
                raw_user_parts.append(f"[工具结果]\n{t}")

    if not raw_user_parts:
        raw_user_parts = [
            t for m in messages if m.role == "user" and (t := _to_text(m.content).strip())
        ]
    if not raw_user_parts:
        raise HTTPException(status_code=400, detail="messages 中缺少 user 内容")

    reminder_parts: List[str] = []
    human_parts: List[str] = []
    for part in raw_user_parts:
        if _is_reminder_text(part):
            reminder_parts.append(part)
        else:
            human_parts.append(part)

    if not human_parts:
        human_parts = reminder_parts
        reminder_parts = []

    instruction_blocks = system_parts + reminder_parts
    user_question = "\n\n".join(human_parts)
    if instruction_blocks:
        query = f"[指令要求]\n{chr(10).join(instruction_blocks)}\n\n[用户问题]\n{user_question}"
    else:
        query = user_question

    return _sanitize_for_yuketang(query)


def _format_history_summary(
    history_msgs: List[Message],
    call_id_to_name: Dict[str, str],
) -> str:
    lines: List[str] = []
    for m in history_msgs:
        if m.role in ("system", "developer"):
            continue
        txt = _to_text(m.content).strip()
        if m.role == "user":
            if txt and not _is_reminder_text(txt):
                lines.append(f"用户：{txt}")
        elif m.role == "assistant":
            if txt:
                lines.append(f"助手：{txt}")
            if m.tool_calls:
                for tc in m.tool_calls:
                    if not isinstance(tc, dict):
                        continue
                    fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                    tname = fn.get("name") or "tool"
                    targs = fn.get("arguments") or "{}"
                    lines.append(f"助手调用工具：{tname}({targs})")
        elif m.role == "tool":
            tname = m.name or call_id_to_name.get(m.tool_call_id or "", "tool")
            clipped = txt[:4000] + ("...(已截断)" if len(txt) > 4000 else "")
            lines.append(f"工具返回[{tname}]：{clipped}")
    return "\n".join(lines)


def _build_payload(
    question: str,
    route: Dict[str, Any],
    conversation_id: Any,
) -> Dict[str, Any]:
    """Build payload matching Yuketang's real browser send-message-stream schema."""
    cid = str(route["classroom_id"])
    cid_val: Any = int(cid) if cid.isdigit() else cid
    is_thinking = bool(route.get("is_thinking", True))

    msg_info: Dict[str, Any] = {
        "templateId": 0,
        "source": 0,
        "content": question,
        "agentId": str(route["agent_id"]),
        "type": "str",
        "files": [],
        "classroom_id": cid_val,
        "classroomId": cid_val,
    }
    if is_thinking:
        msg_info["is_thinking"] = True

    return {
        "messageInfo": msg_info,
        "conversationId": conversation_id,
    }


async def _ensure_conversation_id(
    client: httpx.AsyncClient,
    headers: Dict[str, str],
    route: Dict[str, Any],
) -> Any:
    conv_id = route.get("conversation_id")
    if conv_id is not None and str(conv_id).strip() != "":
        return conv_id

    cap_id, new_conv_id = await resolve_or_create_conversation(
        client=client,
        headers=headers,
        agent_id=route["agent_id"],
        classroom_id=route["classroom_id"],
    )
    if new_conv_id is not None:
        update_agent_conversation(
            agent_id=route["agent_id"],
            classroom_id=route["classroom_id"],
            conversation_id=new_conv_id,
            capability_id=cap_id,
        )
        _emit(
            f"[自动补全] 课程「{route.get('course_name', '')}」已获取会话 ID: {new_conv_id}"
        )
        return new_conv_id

    raise HTTPException(
        status_code=502,
        detail=(
            f"无法自动获取或创建课程「{route.get('course_name', '')}」的会话 ID，"
            "请先在雨课堂网页端打开一次该课程 AI 学伴，或点击“重新扫码同步课程”。"
        ),
    )


async def _create_temp_conversation(
    client: httpx.AsyncClient,
    headers: Dict[str, str],
    route: Dict[str, Any],
) -> Tuple[Any, bool]:
    aid = str(route["agent_id"]).strip()
    cid = str(route["classroom_id"]).strip()
    cap_id = route.get("capability_id")

    if cap_id is None:
        try:
            resolved_cap, resolved_conv = await resolve_or_create_conversation(
                client=client, headers=headers, agent_id=aid, classroom_id=cid
            )
            cap_id = resolved_cap
            if cap_id is not None and resolved_conv is not None:
                update_agent_conversation(aid, cid, resolved_conv, capability_id=cap_id)
        except Exception:
            cap_id = None

    if cap_id is not None:
        create_payload = {
            "capability_id": cap_id,
            "entity_id": int(cid) if cid.isdigit() else cid,
            "entity_type": 1,
            "type": 1,
            "classroom_id": int(cid) if cid.isdigit() else cid,
            "source_id": 0,
            "agent_id": int(aid) if aid.isdigit() else aid,
        }
        try:
            r_create = await client.post(
                CONVERSATION_URL, headers=headers, json=create_payload
            )
            if r_create.status_code == 200:
                d_create = r_create.json()
                conv_data = d_create.get("data") if isinstance(d_create, dict) else None
                if isinstance(conv_data, dict) and conv_data.get("id") is not None:
                    return conv_data["id"], True
        except Exception as exc:
            _emit(f"[会话提示] 创建临时会话失败，回退主会话: {exc}")

    fallback_conv = await _ensure_conversation_id(client, headers, route)
    return fallback_conv, False


async def _delete_temp_conversation(
    client: httpx.AsyncClient,
    headers: Dict[str, str],
    agent_id: str,
    classroom_id: str,
    conv_id: Any,
) -> None:
    if conv_id is None:
        return
    try:
        del_url = (
            f"{CONVERSATION_URL}{conv_id}/"
            f"?agent_id={agent_id}&classroom_id={classroom_id}&workflow_id="
        )
        await client.delete(del_url, headers=headers)
    except Exception:
        pass


def cleanup_all_temp_sessions() -> None:
    """Best-effort synchronous deletion of all temporary API sessions on stop/exit."""
    items = list(_api_sessions.values())
    _api_sessions.clear()
    if not items:
        return
    try:
        with httpx.Client(timeout=httpx.Timeout(4.0, connect=2.0)) as client:
            for st in items:
                if not st.get("is_temp"):
                    continue
                conv_id = st.get("conv_id")
                aid = st.get("agent_id", "")
                cid = st.get("classroom_id", "")
                headers = st.get("headers") or {}
                if conv_id is None or not aid or not cid:
                    continue
                try:
                    del_url = (
                        f"{CONVERSATION_URL}{conv_id}/"
                        f"?agent_id={aid}&classroom_id={cid}&workflow_id="
                    )
                    client.delete(del_url, headers=headers)
                except Exception:
                    pass
    except Exception:
        pass


async def _prepare_session_and_prompt(
    client: httpx.AsyncClient,
    headers: Dict[str, str],
    route: Dict[str, Any],
    req: ChatRequest,
    tool_schemas: Dict[str, Dict[str, Any]],
) -> Tuple[Any, str, Callable[[int], None]]:
    """Select incremental continuation vs. fresh temp session and assemble prompt."""
    aid = str(route["agent_id"]).strip()
    cid = str(route["classroom_id"]).strip()
    route_key = f"{aid}:{cid}"
    active_tools = bool(tool_schemas)

    call_id_to_name: Dict[str, str] = {}
    last_assistant_idx = -1
    for i, m in enumerate(req.messages):
        if m.role == "assistant":
            last_assistant_idx = i
            if m.tool_calls:
                for tc in m.tool_calls:
                    if not isinstance(tc, dict):
                        continue
                    tc_id = tc.get("id")
                    fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                    tname = fn.get("name")
                    if tc_id and tname:
                        call_id_to_name[str(tc_id)] = str(tname)

    cur_prefix_hash = (
        _compute_prefix_hash(req.messages[:last_assistant_idx])
        if last_assistant_idx >= 0
        else ""
    )
    state = _api_sessions.get(route_key)
    can_continue = bool(
        state is not None
        and state.get("conv_id") is not None
        and last_assistant_idx >= 1
        and state.get("sent_count") == last_assistant_idx + 1
        and state.get("prefix_hash") == cur_prefix_hash
        and int(state.get("last_prompt_tokens", 0)) < _ROTATE_TOKEN_THRESHOLD
        and ((not active_tools) or bool(state.get("has_tools")))
    )

    tail_msgs = req.messages[last_assistant_idx + 1 :] if last_assistant_idx >= 0 else req.messages
    tool_outputs: List[str] = []
    reminder_parts: List[str] = []
    human_parts: List[str] = []

    for m in tail_msgs:
        txt = _to_text(m.content).strip()
        if not txt:
            continue
        if m.role == "tool":
            tname = m.name or call_id_to_name.get(m.tool_call_id or "", "tool")
            tool_outputs.append(f"tool: {tname}\n{txt}")
        elif m.role == "user":
            if _is_reminder_text(txt):
                reminder_parts.append(txt)
            else:
                human_parts.append(txt)

    if not human_parts and not tool_outputs and not can_continue:
        fallback_users = [
            _to_text(m.content).strip()
            for m in req.messages
            if m.role == "user" and _to_text(m.content).strip()
        ]
        if fallback_users:
            human_parts = [fallback_users[-1]]
        elif reminder_parts:
            human_parts = reminder_parts
            reminder_parts = []
        else:
            raise HTTPException(status_code=400, detail="messages 中缺少 user 内容")

    if can_continue and state is not None:
        conv_id = state["conv_id"]
        is_temp = bool(state.get("is_temp"))
        had_tools = bool(state.get("has_tools"))

        blocks: List[str] = []
        if active_tools and not had_tools:
            blocks.append(format_tools_prompt(req.tools, req.tool_choice))
        if reminder_parts:
            blocks.append("[环境更新]\n" + "\n".join(reminder_parts))
        if tool_outputs:
            blocks.append("[工具执行结果 (Tool Output)]\n" + "\n\n---\n".join(tool_outputs))
        if human_parts:
            blocks.append("[用户补充]\n" + "\n\n".join(human_parts))
        elif tool_outputs:
            blocks.append(
                "请基于以上工具执行结果继续任务："
                "若仍需调用工具，请严格使用可用工具清单中的真实工具名与必填参数输出 <tool_call>；"
                "若任务已完成或需向用户汇报，请直接输出回复。"
            )
        elif not blocks:
            blocks.append("请继续。")

        query = _sanitize_for_yuketang("\n\n".join(blocks))
        mode_tag = "增量续接"
    else:
        if state and state.get("is_temp") and state.get("conv_id") is not None:
            old_conv = state["conv_id"]
            if old_conv != route.get("conversation_id"):
                await _delete_temp_conversation(client, headers, aid, cid, old_conv)

        conv_id, is_temp = await _create_temp_conversation(client, headers, route)
        had_tools = False

        system_parts = [
            t
            for m in req.messages
            if m.role in ("system", "developer") and (t := _to_text(m.content).strip())
        ]
        instruction_blocks = system_parts + reminder_parts
        tools_prompt = format_tools_prompt(req.tools, req.tool_choice) if active_tools else ""

        sections: List[str] = []
        if instruction_blocks:
            sections.append("[指令要求]\n" + "\n".join(instruction_blocks))
        if tools_prompt:
            sections.append(tools_prompt)
        if last_assistant_idx >= 0:
            hist = _format_history_summary(req.messages[: last_assistant_idx + 1], call_id_to_name)
            if hist:
                sections.append("[历史对话记录]\n" + hist)
        if tool_outputs:
            sections.append("[工具执行结果 (Tool Output)]\n" + "\n\n---\n".join(tool_outputs))
        if human_parts:
            sections.append("[用户问题]\n" + "\n\n".join(human_parts))
        elif tool_outputs:
            sections.append(
                "请基于以上工具执行结果继续任务："
                "若仍需调用工具，请严格使用可用工具清单中的真实工具名与必填参数输出 <tool_call>；"
                "若任务已完成或需向用户汇报，请直接输出回复。"
            )

        query = _sanitize_for_yuketang("\n\n".join(sections))
        mode_tag = "新建临时会话" if is_temp else "主会话兜底"

    new_prefix_hash = _compute_prefix_hash(req.messages)
    new_sent_count = len(req.messages) + 1
    new_has_tools = active_tools or had_tools

    def on_complete(prompt_tokens: int) -> None:
        _api_sessions[route_key] = {
            "conv_id": conv_id,
            "is_temp": is_temp,
            "agent_id": aid,
            "classroom_id": cid,
            "headers": dict(headers),
            "sent_count": new_sent_count,
            "prefix_hash": new_prefix_hash,
            "last_prompt_tokens": int(prompt_tokens or 0),
            "has_tools": new_has_tools,
        }

    _emit(f"[会话/{mode_tag}] conv={conv_id} | len={len(query)} chars")
    return conv_id, query, on_complete


@app.get("/health")
async def health():
    cfg = load_config()
    agents = get_agents_list(cfg)
    return {
        "status": "ok",
        "version": APP_VERSION,
        "auth_ready": is_auth_ready(cfg),
        "agents_count": len(agents),
        "today_usage": get_today_usage(),
        "daily_limit": int(cfg.get("server", {}).get("daily_limit", 80)),
        "models": list(build_model_map(cfg).keys()),
    }


@app.get("/v1/models")
async def list_models(authorization: Optional[str] = Header(default=None)):
    cfg = load_config()
    _check_auth(authorization, str(cfg.get("server", {}).get("api_key", "")))
    model_map = build_model_map(cfg)
    now = int(time.time())
    return {
        "object": "list",
        "data": [
            {
                "id": m,
                "object": "model",
                "created": now,
                "owned_by": "yuketang",
                "course_name": info.get("course_name", ""),
            }
            for m, info in model_map.items()
        ],
    }


@app.post("/v1/chat/completions")
async def chat_completions(
    req: ChatRequest,
    authorization: Optional[str] = Header(default=None),
):
    cfg = load_config()
    server_cfg = cfg.get("server", {})
    _check_auth(authorization, str(server_cfg.get("api_key", "")))

    if not is_auth_ready(cfg):
        raise HTTPException(
            status_code=503,
            detail="尚未登录雨课堂，请先在软件界面点击“一键扫码登录”。",
        )

    model_map = build_model_map(cfg)
    model_name = req.model if req.model in model_map else next(iter(model_map.keys()))
    route = model_map[model_name]
    base_headers = dict(cfg.get("auth", {}).get("headers", {}))
    headers = augment_headers_for_course(
        base_headers=base_headers,
        university_id=str(route.get("university_id") or ""),
        classroom_id=str(route["classroom_id"]),
    )
    min_interval = float(server_cfg.get("min_interval_sec", 3.0))
    daily_limit = int(server_cfg.get("daily_limit", 80))
    tool_schemas = normalize_tool_schemas(req.tools) if req.tool_choice != "none" else {}

    chat_id = f"chatcmpl-{uuid.uuid4().hex[:24]}"
    created = int(time.time())

    if req.stream:
        async def event_generator():
            global _last_call_ts
            async with _lock:
                _check_and_consume_quota(daily_limit)
                wait = min_interval - (time.time() - _last_call_ts)
                if wait > 0:
                    await asyncio.sleep(wait)

                usage_data = None
                content_buf = ""
                emitted_any_content = False
                try:
                    async with httpx.AsyncClient(
                        timeout=httpx.Timeout(120.0, connect=15.0)
                    ) as client:
                        conv_id, question, on_complete = await _prepare_session_and_prompt(
                            client=client,
                            headers=headers,
                            route=route,
                            req=req,
                            tool_schemas=tool_schemas,
                        )
                        short_q = question.replace("\n", " ")[:40]
                        _emit(
                            f"[请求/流式] model={model_name} | tools={len(tool_schemas)} | {short_q}..."
                        )
                        payload = _build_payload(question, route, conv_id)

                        async with client.stream(
                            "POST", YKT_STREAM_URL, headers=headers, json=payload
                        ) as resp:
                            if resp.status_code != 200:
                                err = (await resp.aread()).decode("utf-8", errors="replace")
                                _emit(f"[错误] 上游 HTTP {resp.status_code}: {err[:120]}")
                                err_chunk = {
                                    "error": {
                                        "message": f"YKT HTTP {resp.status_code}: {err}"
                                    }
                                }
                                yield f"data: {json.dumps(err_chunk, ensure_ascii=False)}\n\n"
                                yield "data: [DONE]\n\n"
                                return

                            async for line in resp.aiter_lines():
                                if not line:
                                    continue
                                try:
                                    data = json.loads(line)
                                except json.JSONDecodeError:
                                    continue

                                up_err = _extract_upstream_error(data)
                                if up_err:
                                    _emit(f"[上游错误] {up_err[:160]}")
                                    err_chunk = {
                                        "error": {"message": f"上游雨课堂报错: {up_err}"}
                                    }
                                    yield f"data: {json.dumps(err_chunk, ensure_ascii=False)}\n\n"
                                    yield "data: [DONE]\n\n"
                                    return

                                if "usage" in data and isinstance(data["usage"], dict):
                                    u = data["usage"]
                                    usage_data = {
                                        "prompt_tokens": u.get("prompt_tokens", 0),
                                        "completion_tokens": u.get("completion_tokens", 0),
                                        "total_tokens": u.get("total_tokens", 0),
                                    }

                                if data.get("reasoning_content"):
                                    chunk = {
                                        "id": chat_id,
                                        "object": "chat.completion.chunk",
                                        "created": created,
                                        "model": model_name,
                                        "choices": [
                                            {
                                                "index": 0,
                                                "delta": {
                                                    "reasoning_content": data["reasoning_content"]
                                                },
                                                "finish_reason": None,
                                            }
                                        ],
                                    }
                                    yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"

                                if data.get("content"):
                                    c_part = data["content"]
                                    if not tool_schemas:
                                        emitted_any_content = True
                                        chunk = {
                                            "id": chat_id,
                                            "object": "chat.completion.chunk",
                                            "created": created,
                                            "model": model_name,
                                            "choices": [
                                                {
                                                    "index": 0,
                                                    "delta": {"content": c_part},
                                                    "finish_reason": None,
                                                }
                                            ],
                                        }
                                        yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"
                                    else:
                                        content_buf += c_part
                                        safe_text, content_buf = split_safe_stream_prefix(
                                            content_buf
                                        )
                                        if safe_text and (
                                            emitted_any_content or safe_text.strip()
                                        ):
                                            emitted_any_content = True
                                            chunk = {
                                                "id": chat_id,
                                                "object": "chat.completion.chunk",
                                                "created": created,
                                                "model": model_name,
                                                "choices": [
                                                    {
                                                        "index": 0,
                                                        "delta": {"content": safe_text},
                                                        "finish_reason": None,
                                                    }
                                                ],
                                            }
                                            yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"

                    finish_reason = "stop"
                    if tool_schemas:
                        rem_text, tool_calls = parse_tool_calls(content_buf, tool_schemas)
                        if tool_calls:
                            if rem_text:
                                chunk = {
                                    "id": chat_id,
                                    "object": "chat.completion.chunk",
                                    "created": created,
                                    "model": model_name,
                                    "choices": [
                                        {
                                            "index": 0,
                                            "delta": {"content": rem_text},
                                            "finish_reason": None,
                                        }
                                    ],
                                }
                                yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"

                            tc_names = ", ".join(tc["function"]["name"] for tc in tool_calls)
                            _emit(f"[工具调用] model={model_name} -> {tc_names}")
                            for idx, tc in enumerate(tool_calls):
                                head_chunk = {
                                    "id": chat_id,
                                    "object": "chat.completion.chunk",
                                    "created": created,
                                    "model": model_name,
                                    "choices": [
                                        {
                                            "index": 0,
                                            "delta": {
                                                "tool_calls": [
                                                    {
                                                        "index": idx,
                                                        "id": tc["id"],
                                                        "type": "function",
                                                        "function": {
                                                            "name": tc["function"]["name"],
                                                            "arguments": "",
                                                        },
                                                    }
                                                ]
                                            },
                                            "finish_reason": None,
                                        }
                                    ],
                                }
                                yield f"data: {json.dumps(head_chunk, ensure_ascii=False)}\n\n"
                                args_chunk = {
                                    "id": chat_id,
                                    "object": "chat.completion.chunk",
                                    "created": created,
                                    "model": model_name,
                                    "choices": [
                                        {
                                            "index": 0,
                                            "delta": {
                                                "tool_calls": [
                                                    {
                                                        "index": idx,
                                                        "function": {
                                                            "arguments": tc["function"]["arguments"]
                                                        },
                                                    }
                                                ]
                                            },
                                            "finish_reason": None,
                                        }
                                    ],
                                }
                                yield f"data: {json.dumps(args_chunk, ensure_ascii=False)}\n\n"
                            finish_reason = "tool_calls"
                        elif content_buf:
                            chunk = {
                                "id": chat_id,
                                "object": "chat.completion.chunk",
                                "created": created,
                                "model": model_name,
                                "choices": [
                                    {
                                        "index": 0,
                                        "delta": {"content": content_buf},
                                        "finish_reason": None,
                                    }
                                ],
                            }
                            yield f"data: {json.dumps(chunk, ensure_ascii=False)}\n\n"

                    on_complete(int((usage_data or {}).get("prompt_tokens", 0)))

                    final_chunk: Dict[str, Any] = {
                        "id": chat_id,
                        "object": "chat.completion.chunk",
                        "created": created,
                        "model": model_name,
                        "choices": [{"index": 0, "delta": {}, "finish_reason": finish_reason}],
                    }
                    if usage_data:
                        final_chunk["usage"] = usage_data
                    yield f"data: {json.dumps(final_chunk, ensure_ascii=False)}\n\n"
                    yield "data: [DONE]\n\n"
                    _emit(
                        f"[完成/流式] finish={finish_reason} | "
                        f"prompt_tok={(usage_data or {}).get('prompt_tokens', 0)} | "
                        f"今日已调用 {get_today_usage()}/{daily_limit}"
                    )
                except HTTPException as exc:
                    _emit(f"[错误] {exc.detail}")
                    err_chunk = {"error": {"message": str(exc.detail)}}
                    yield f"data: {json.dumps(err_chunk, ensure_ascii=False)}\n\n"
                    yield "data: [DONE]\n\n"
                except Exception as exc:
                    _emit(f"[异常] {exc}")
                    err_chunk = {"error": {"message": str(exc)}}
                    yield f"data: {json.dumps(err_chunk, ensure_ascii=False)}\n\n"
                    yield "data: [DONE]\n\n"
                finally:
                    _last_call_ts = time.time()

        return StreamingResponse(event_generator(), media_type="text/event-stream")

    global _last_call_ts
    async with _lock:
        _check_and_consume_quota(daily_limit)
        wait = min_interval - (time.time() - _last_call_ts)
        if wait > 0:
            await asyncio.sleep(wait)

        content_parts: List[str] = []
        reasoning_parts: List[str] = []
        usage_data = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
        try:
            async with httpx.AsyncClient(
                timeout=httpx.Timeout(120.0, connect=15.0)
            ) as client:
                conv_id, question, on_complete = await _prepare_session_and_prompt(
                    client=client,
                    headers=headers,
                    route=route,
                    req=req,
                    tool_schemas=tool_schemas,
                )
                short_q = question.replace("\n", " ")[:40]
                _emit(f"[请求] model={model_name} | tools={len(tool_schemas)} | {short_q}...")
                payload = _build_payload(question, route, conv_id)

                async with client.stream(
                    "POST", YKT_STREAM_URL, headers=headers, json=payload
                ) as resp:
                    if resp.status_code != 200:
                        err = (await resp.aread()).decode("utf-8", errors="replace")
                        _emit(f"[错误] 上游 HTTP {resp.status_code}: {err[:120]}")
                        raise HTTPException(
                            status_code=resp.status_code,
                            detail=f"上游雨课堂报错（可能是 Cookie 过期，请重新扫码登录）: {err}",
                        )
                    async for line in resp.aiter_lines():
                        if not line:
                            continue
                        try:
                            data = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        up_err = _extract_upstream_error(data)
                        if up_err:
                            _emit(f"[上游错误] {up_err[:160]}")
                            raise HTTPException(
                                status_code=502,
                                detail=f"上游雨课堂报错: {up_err}",
                            )
                        if data.get("reasoning_content"):
                            reasoning_parts.append(data["reasoning_content"])
                        if data.get("content"):
                            content_parts.append(data["content"])
                        if "usage" in data and isinstance(data["usage"], dict):
                            u = data["usage"]
                            usage_data = {
                                "prompt_tokens": u.get("prompt_tokens", 0),
                                "completion_tokens": u.get("completion_tokens", 0),
                                "total_tokens": u.get("total_tokens", 0),
                            }
        finally:
            _last_call_ts = time.time()

    raw_content = "".join(content_parts)
    if tool_schemas:
        clean_text, tool_calls = parse_tool_calls(raw_content, tool_schemas)
    else:
        clean_text, tool_calls = raw_content, []

    on_complete(int(usage_data.get("prompt_tokens", 0)))

    if tool_calls:
        tc_names = ", ".join(tc["function"]["name"] for tc in tool_calls)
        _emit(f"[工具调用] model={model_name} -> {tc_names}")
        msg: Dict[str, Any] = {
            "role": "assistant",
            "content": clean_text or None,
            "tool_calls": tool_calls,
        }
        finish_reason = "tool_calls"
    else:
        msg = {"role": "assistant", "content": clean_text}
        finish_reason = "stop"

    if reasoning_parts:
        msg["reasoning_content"] = "".join(reasoning_parts)

    _emit(
        f"[完成] finish={finish_reason} | prompt_tok={usage_data.get('prompt_tokens', 0)} | "
        f"今日已调用 {get_today_usage()}/{daily_limit}"
    )

    return {
        "id": chat_id,
        "object": "chat.completion",
        "created": created,
        "model": model_name,
        "choices": [{"index": 0, "message": msg, "finish_reason": finish_reason}],
        "usage": usage_data,
    }
