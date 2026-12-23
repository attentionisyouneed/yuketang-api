"""Runtime configuration management for Yuketang 2API.

Stores user credentials and settings strictly in %APPDATA%\\Yuketang2API\\config.json
so the executable and installer never contain hardcoded cookies or account IDs.
"""

from __future__ import annotations

import json
import os
import secrets
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

APP_NAME = "Yuketang2API"
APP_VERSION = "1.2.0"
YKT_BASE_ORIGIN = "https://www.yuketang.cn"
YKT_STREAM_URL = (
    f"{YKT_BASE_ORIGIN}/api/v3/ai/online-courseware/"
    "capability-conversation/send-message-stream"
)


def get_data_dir() -> Path:
    """Return a writable per-user data directory for config and logs."""
    appdata = os.environ.get("APPDATA")
    if appdata:
        base = Path(appdata)
    else:
        base = Path.home() / ".config"
    data_dir = base / APP_NAME
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


CONFIG_PATH = get_data_dir() / "config.json"
LOG_PATH = get_data_dir() / "yuketang2api.log"


def default_config() -> Dict[str, Any]:
    return {
        "server": {
            "host": "127.0.0.1",
            "port": 8000,
            "api_key": "sk-ykt-local",
            "min_interval_sec": 3.0,
            "daily_limit": 80,
        },
        "auth": {
            "captured_at": "",
            "headers": {},
            "university_id": "",
            "agent_id": "",
            "classroom_id": "",
            "conversation_id": None,
            "agents": [],
        },
    }


def load_config() -> Dict[str, Any]:
    cfg = default_config()
    if not CONFIG_PATH.exists():
        return cfg
    try:
        raw = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except Exception:
        return cfg
    if isinstance(raw, dict):
        if isinstance(raw.get("server"), dict):
            cfg["server"].update(raw["server"])
        if isinstance(raw.get("auth"), dict):
            cfg["auth"].update(raw["auth"])
            if not isinstance(cfg["auth"].get("agents"), list):
                cfg["auth"]["agents"] = []
    return cfg


def save_config(cfg: Dict[str, Any]) -> Path:
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    return CONFIG_PATH


def save_agents_capture(
    headers: Dict[str, str],
    agents: List[Dict[str, Any]],
    university_id: str = "",
) -> Dict[str, Any]:
    cfg = load_config()
    primary = agents[0] if agents else {}
    resolved_univ = str(
        university_id
        or primary.get("university_id", "")
        or headers.get("university-id", "")
        or headers.get("uv-id", "")
    )
    cfg["auth"] = {
        "captured_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "headers": headers,
        "university_id": resolved_univ,
        "agent_id": str(primary.get("agent_id", "")),
        "classroom_id": str(primary.get("classroom_id", "")),
        "conversation_id": primary.get("conversation_id"),
        "agents": list(agents),
    }
    save_config(cfg)
    return cfg


def save_auth_capture(
    headers: Dict[str, str],
    agent_id: str,
    classroom_id: str,
    conversation_id: Any = None,
    university_id: str = "",
    capability_id: Any = None,
    course_name: str = "",
    class_name: str = "",
    university_name: str = "",
) -> Dict[str, Any]:
    resolved_univ = str(
        university_id or headers.get("university-id", "") or headers.get("uv-id", "")
    )
    agent_entry = {
        "agent_id": str(agent_id),
        "classroom_id": str(classroom_id),
        "capability_id": capability_id,
        "conversation_id": conversation_id,
        "course_name": str(course_name or f"课程-{classroom_id}"),
        "class_name": str(class_name or ""),
        "university_id": resolved_univ,
        "university_name": str(university_name or ""),
    }
    return save_agents_capture(
        headers=headers,
        agents=[agent_entry],
        university_id=resolved_univ,
    )


def update_agent_conversation(
    agent_id: str,
    classroom_id: str,
    conversation_id: Any,
    capability_id: Any = None,
) -> Dict[str, Any]:
    """Persist a lazily resolved conversation_id (and optional capability_id)."""
    cfg = load_config()
    auth = cfg.setdefault("auth", {})
    aid = str(agent_id).strip()
    cid = str(classroom_id).strip()
    updated = False
    agents = auth.get("agents")
    if isinstance(agents, list):
        for item in agents:
            if (
                str(item.get("agent_id", "")).strip() == aid
                and str(item.get("classroom_id", "")).strip() == cid
            ):
                item["conversation_id"] = conversation_id
                if capability_id is not None:
                    item["capability_id"] = capability_id
                updated = True
                break
    if (
        str(auth.get("agent_id", "")).strip() == aid
        and str(auth.get("classroom_id", "")).strip() == cid
    ):
        auth["conversation_id"] = conversation_id
        updated = True
    if updated:
        save_config(cfg)
    return cfg


def generate_api_key() -> str:
    return f"sk-ykt-{secrets.token_urlsafe(16)}"


def get_agents_list(cfg: Dict[str, Any]) -> List[Dict[str, Any]]:
    auth = cfg.get("auth", {})
    raw_agents = auth.get("agents")
    valid_agents: List[Dict[str, Any]] = []
    if isinstance(raw_agents, list) and raw_agents:
        for item in raw_agents:
            if not isinstance(item, dict):
                continue
            aid = str(item.get("agent_id", "")).strip()
            cid = str(item.get("classroom_id", "")).strip()
            if aid and cid:
                valid_agents.append(
                    {
                        "agent_id": aid,
                        "classroom_id": cid,
                        "capability_id": item.get("capability_id"),
                        "conversation_id": item.get("conversation_id"),
                        "course_name": str(item.get("course_name") or f"课程-{cid}").strip(),
                        "class_name": str(item.get("class_name") or "").strip(),
                        "university_id": str(
                            item.get("university_id") or auth.get("university_id") or ""
                        ).strip(),
                        "university_name": str(item.get("university_name") or "").strip(),
                    }
                )
        if valid_agents:
            return valid_agents

    # Legacy single-agent fallback
    agent_id = str(auth.get("agent_id", "")).strip()
    classroom_id = str(auth.get("classroom_id", "")).strip()
    if agent_id and classroom_id:
        return [
            {
                "agent_id": agent_id,
                "classroom_id": classroom_id,
                "capability_id": None,
                "conversation_id": auth.get("conversation_id"),
                "course_name": f"课程-{classroom_id}",
                "class_name": "",
                "university_id": str(auth.get("university_id") or "").strip(),
                "university_name": "",
            }
        ]
    return []


def build_model_map(cfg: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    model_map: Dict[str, Dict[str, Any]] = {}
    used_base_names: set[str] = set()
    for agent in get_agents_list(cfg):
        aid = agent["agent_id"]
        cid = agent["classroom_id"]
        base_name = f"ykt-agent-{aid}"
        if base_name in used_base_names:
            base_name = f"ykt-agent-{aid}-{cid}"
        used_base_names.add(base_name)

        common = {
            "agent_id": aid,
            "classroom_id": cid,
            "capability_id": agent.get("capability_id"),
            "conversation_id": agent.get("conversation_id"),
            "university_id": agent.get("university_id", ""),
            "course_name": agent.get("course_name", f"课程-{cid}"),
            "class_name": agent.get("class_name", ""),
        }
        model_map[base_name] = {**common, "is_thinking": True}
        model_map[f"{base_name}-fast"] = {**common, "is_thinking": False}
    return model_map


def is_auth_ready(cfg: Optional[Dict[str, Any]] = None) -> bool:
    if cfg is None:
        cfg = load_config()
    headers = cfg.get("auth", {}).get("headers") or {}
    return bool(headers.get("Cookie") and get_agents_list(cfg))
