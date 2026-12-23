"""OpenAI function/tool-calling bridge for Yuketang's plain-text chat endpoint.

Yuketang's backend API does not accept an OpenAI `tools` field, yet its underlying
DeepSeek model understands tool schemas injected into the prompt and emits either
native DSML tags (<｜｜DSML｜｜ calls>...) or XML <tool_call> JSON blocks.

This module:
  1. Formats OpenAI `tools` schemas compactly into prompt instructions
  2. Holds back partial tool-call tags during SSE streaming so raw tags never leak
  3. Parses both DeepSeek DSML and <tool_call> JSON into OpenAI `tool_calls`
     with schema-aware type coercion and safe alias fallback (bash -> pwsh)
"""

from __future__ import annotations

import json
import re
import uuid
from typing import Any, Dict, List, Optional, Tuple

_PIPE = r"(?:[｜|]{1,2})"
_DSML_CALLS_RE = re.compile(
    rf"<{_PIPE}\s*DSML\s*{_PIPE}\s*(?:function_)?calls\s*>(.*?)</{_PIPE}\s*DSML\s*{_PIPE}\s*(?:function_)?calls\s*>",
    re.DOTALL,
)
_DSML_INVOKE_RE = re.compile(
    rf"<{_PIPE}\s*DSML\s*{_PIPE}\s*invoke\s+name=[\"']([^\"']+)[\"'][^>]*>(.*?)</{_PIPE}\s*DSML\s*{_PIPE}\s*invoke\s*>",
    re.DOTALL,
)
_DSML_PARAM_RE = re.compile(
    rf"<{_PIPE}\s*DSML\s*{_PIPE}\s*parameter\s+([^>]*)>(.*?)</{_PIPE}\s*DSML\s*{_PIPE}\s*parameter\s*>",
    re.DOTALL,
)
_ATTR_NAME_RE = re.compile(r'name=["\']([^"\']+)["\']')
_ATTR_STRING_RE = re.compile(r'string=["\'](true|false)["\']', re.IGNORECASE)
_STRAY_DSML_TAG_RE = re.compile(rf"</?{_PIPE}\s*DSML\s*{_PIPE}[^>]*>", re.DOTALL)

_XML_TOOL_CALL_RE = re.compile(
    r"<tool_call>\s*(.*?)\s*</tool_call>",
    re.DOTALL | re.IGNORECASE,
)
_CODE_FENCE_RE = re.compile(r"^```(?:json)?\s*|\s*```$", re.IGNORECASE)

_START_MARKERS = (
    "<tool_call",
    "</tool_call",
    "<｜",
    "</｜",
    "<|DSML",
    "</|DSML",
    "<||DSML",
    "</||DSML",
)
_PARTIAL_PREFIX_TARGETS = (
    "<tool_call",
    "</tool_call",
    "<｜DSML",
    "</｜DSML",
    "<｜｜DSML",
    "</｜｜DSML",
    "<|DSML",
    "</|DSML",
    "<||DSML",
    "</||DSML",
)


def normalize_tool_schemas(
    tools: Optional[List[Dict[str, Any]]],
) -> Dict[str, Dict[str, Any]]:
    """Map tool name -> {name, description, parameters} from OpenAI tools list."""
    schemas: Dict[str, Dict[str, Any]] = {}
    if not tools or not isinstance(tools, list):
        return schemas
    for raw_t in tools:
        if not isinstance(raw_t, dict):
            continue
        fn = raw_t.get("function") if isinstance(raw_t.get("function"), dict) else raw_t
        name = str(fn.get("name") or "").strip()
        if not name:
            continue
        schemas[name] = {
            "name": name,
            "description": str(fn.get("description") or ""),
            "parameters": fn.get("parameters") if isinstance(fn.get("parameters"), dict) else {},
        }
    return schemas


def format_tools_prompt(
    tools: Optional[List[Dict[str, Any]]],
    tool_choice: Any = None,
) -> str:
    """Render OpenAI tool schemas compactly for injection into Yuketang text prompt."""
    if not tools or tool_choice == "none":
        return ""
    schemas = normalize_tool_schemas(tools)
    if not schemas:
        return ""

    lines = [
        "[可用工具定义 (Available Tools)]",
        "你当前处于具备真实工具执行能力的 Agent 环境中。"
        "当需要调用工具时，严禁猜测未列出的工具名（例如不要用 bash，Windows 下请用清单中的 pwsh 等真实工具名），"
        "必须严格按参数 schema（含所有带 * 的必填字段）输出如下 XML 格式（可一次输出多个 <tool_call>）：",
        "<tool_call>",
        '{"name": "工具名", "arguments": {"参数名": "参数值"}}',
        "</tool_call>",
        "输出 <tool_call> 后立即停止本轮回复，等待系统返回 [工具执行结果] 后再继续。",
    ]

    if isinstance(tool_choice, dict):
        forced_name = str(((tool_choice.get("function") or {}).get("name")) or "").strip()
        if forced_name:
            lines.append(f"【强制要求】本轮必须调用工具：{forced_name}。")
    elif tool_choice == "required":
        lines.append("【强制要求】本轮必须至少调用一个清单中的工具。")

    lines.append("工具清单：")
    for name, fn in schemas.items():
        desc_lines = [x.strip() for x in (fn.get("description") or "").splitlines() if x.strip()]
        desc = desc_lines[0][:140] if desc_lines else ""
        params = fn.get("parameters") or {}
        props = params.get("properties") if isinstance(params.get("properties"), dict) else {}
        req = set(params.get("required") or [])
        arg_parts: List[str] = []
        for k, v in props.items():
            if not isinstance(v, dict):
                continue
            tp = v.get("type", "any")
            if isinstance(tp, list):
                tp = "|".join(str(x) for x in tp)
            if isinstance(v.get("enum"), list) and v["enum"]:
                tp = "|".join(json.dumps(x, ensure_ascii=False) for x in v["enum"][:8])
            mark = "*" if k in req else "?"
            p_lines = [x.strip() for x in (v.get("description") or "").splitlines() if x.strip()]
            pdesc = p_lines[0][:60] if p_lines else ""
            arg_parts.append(f"{k}{mark}:{tp}" + (f"({pdesc})" if pdesc else ""))
        lines.append(f"- {name}({', '.join(arg_parts)}): {desc}")

    return "\n".join(lines)


def _normalize_single_call(
    name: str,
    args_raw: Any,
    tool_schemas: Dict[str, Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    tool_name = str(name or "").strip()
    if not tool_name:
        return None

    # Safe alias fallback for DeepSeek pretraining habit on Windows
    if tool_name == "bash" and "bash" not in tool_schemas and "pwsh" in tool_schemas:
        tool_name = "pwsh"

    args_dict: Dict[str, Any]
    if isinstance(args_raw, dict):
        args_dict = dict(args_raw)
    elif isinstance(args_raw, str) and args_raw.strip():
        try:
            loaded = json.loads(args_raw)
            args_dict = dict(loaded) if isinstance(loaded, dict) else {}
        except Exception:
            args_dict = {}
    else:
        args_dict = {}

    schema = tool_schemas.get(tool_name)
    params = (schema or {}).get("parameters") or {}
    props = params.get("properties") if isinstance(params.get("properties"), dict) else {}
    required = set(params.get("required") or [])

    for k, v in list(args_dict.items()):
        prop = props.get(k) if isinstance(props.get(k), dict) else {}
        ptype = prop.get("type")
        if isinstance(ptype, list):
            ptype = next((t for t in ptype if t != "null"), None)
        if isinstance(v, str):
            sv = v.strip()
            if ptype == "integer":
                try:
                    args_dict[k] = int(sv)
                except ValueError:
                    pass
            elif ptype == "number":
                try:
                    args_dict[k] = float(sv)
                except ValueError:
                    pass
            elif ptype == "boolean" and sv.lower() in ("true", "false"):
                args_dict[k] = sv.lower() == "true"
            elif ptype in ("array", "object"):
                try:
                    args_dict[k] = json.loads(sv)
                except Exception:
                    pass

    if tool_name == "pwsh" and "description" in required and not str(args_dict.get("description") or "").strip():
        args_dict["description"] = "Execute PowerShell command"

    return {
        "id": f"call_{uuid.uuid4().hex[:24]}",
        "type": "function",
        "function": {
            "name": tool_name,
            "arguments": json.dumps(args_dict, ensure_ascii=False),
        },
    }


def _parse_dsml_invoke(
    name: str,
    invoke_body: str,
    tool_schemas: Dict[str, Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    args: Dict[str, Any] = {}
    for pm in _DSML_PARAM_RE.finditer(invoke_body):
        attrs, raw_val = pm.group(1), pm.group(2)
        m_name = _ATTR_NAME_RE.search(attrs)
        if not m_name:
            continue
        param_name = m_name.group(1).strip()
        m_str = _ATTR_STRING_RE.search(attrs)
        val: Any = raw_val
        if m_str and m_str.group(1).lower() == "false":
            try:
                val = json.loads(raw_val.strip())
            except Exception:
                val = raw_val
        args[param_name] = val
    return _normalize_single_call(name, args, tool_schemas)


def parse_tool_calls(
    text: str,
    tool_schemas: Dict[str, Dict[str, Any]],
) -> Tuple[str, List[Dict[str, Any]]]:
    """Extract DeepSeek DSML and <tool_call> JSON tool calls from model output text."""
    if not text:
        return "", []

    tool_calls: List[Dict[str, Any]] = []
    remaining = text

    # Format 1a: <｜｜DSML｜｜ calls>...</｜｜DSML｜｜ calls>
    def _replace_dsml_block(match: re.Match[str]) -> str:
        inner = match.group(1)
        found_any = False
        for inv in _DSML_INVOKE_RE.finditer(inner):
            tc = _parse_dsml_invoke(inv.group(1), inv.group(2), tool_schemas)
            if tc:
                tool_calls.append(tc)
                found_any = True
        return "" if found_any else match.group(0)

    remaining = _DSML_CALLS_RE.sub(_replace_dsml_block, remaining)

    # Format 1b: bare <｜｜DSML｜｜ invoke ...>...</｜｜DSML｜｜ invoke> (if outer wrapper omitted)
    def _replace_bare_invoke(match: re.Match[str]) -> str:
        tc = _parse_dsml_invoke(match.group(1), match.group(2), tool_schemas)
        if tc:
            tool_calls.append(tc)
            return ""
        return match.group(0)

    remaining = _DSML_INVOKE_RE.sub(_replace_bare_invoke, remaining)

    # Format 2: <tool_call>{"name": ..., "arguments": {...}}</tool_call>
    def _replace_xml_call(match: re.Match[str]) -> str:
        raw_inner = _CODE_FENCE_RE.sub("", match.group(1).strip()).strip()
        if not raw_inner:
            return match.group(0)
        try:
            parsed = json.loads(raw_inner)
        except Exception:
            return match.group(0)

        items = parsed if isinstance(parsed, list) else [parsed]
        found_any = False
        for item in items:
            if not isinstance(item, dict):
                continue
            fn_obj = item.get("function") if isinstance(item.get("function"), dict) else item
            tc_name = fn_obj.get("name") or item.get("tool")
            tc_args = fn_obj.get("arguments")
            if tc_args is None:
                tc_args = fn_obj.get("parameters") if "parameters" in fn_obj else {}
            tc = _normalize_single_call(tc_name, tc_args, tool_schemas)
            if tc:
                tool_calls.append(tc)
                found_any = True
        return "" if found_any else match.group(0)

    remaining = _XML_TOOL_CALL_RE.sub(_replace_xml_call, remaining)

    if tool_calls:
        remaining = _STRAY_DSML_TAG_RE.sub("", remaining)

    return remaining.strip(), tool_calls


def split_safe_stream_prefix(buf: str) -> Tuple[str, str]:
    """Split streaming text into (safe_to_emit, hold_in_buffer) so tags never leak."""
    if not buf:
        return "", ""

    earliest_idx: Optional[int] = None
    lower_buf = buf.lower()
    for marker in _START_MARKERS:
        idx = lower_buf.find(marker.lower()) if marker == "<tool_call" else buf.find(marker)
        if idx != -1 and (earliest_idx is None or idx < earliest_idx):
            earliest_idx = idx
    if earliest_idx is not None:
        return buf[:earliest_idx], buf[earliest_idx:]

    # Hold trailing partial prefix (e.g. "<", "<t", "<｜", "<｜｜", "<|D")
    max_tail = min(len(buf), 16)
    tail_start = len(buf) - max_tail
    lt_pos = buf.rfind("<", tail_start)
    if lt_pos != -1:
        suffix = buf[lt_pos:]
        lower_suffix = suffix.lower()
        for target in _PARTIAL_PREFIX_TARGETS:
            if target.lower().startswith(lower_suffix):
                return buf[:lt_pos], suffix

    return buf, ""
