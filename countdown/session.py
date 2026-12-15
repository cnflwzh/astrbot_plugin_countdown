from __future__ import annotations

from typing import Any


def _call(obj: Any, name: str, default: str = "") -> str:
    method = getattr(obj, name, None)
    if not callable(method):
        return default
    try:
        value = method()
    except Exception:
        return default
    return "" if value is None else str(value)


def platform_id(event: Any) -> str:
    return _call(event, "get_platform_id")


def platform_name(event: Any) -> str:
    return _call(event, "get_platform_name")


def group_id(event: Any) -> str:
    value = _call(event, "get_group_id")
    if value:
        return value
    message_obj = getattr(event, "message_obj", None)
    return str(getattr(message_obj, "group_id", "") or "")


def sender_id(event: Any) -> str:
    return _call(event, "get_sender_id")


def is_group_message(event: Any) -> bool:
    return bool(group_id(event))


def session_key(event: Any) -> str:
    gid = group_id(event)
    pid = platform_id(event)
    # Only an instance ID can distinguish multiple bots of the same type.
    if not pid.strip() or ":" in pid:
        return ""
    umo = str(getattr(event, "unified_msg_origin", "") or "")
    if gid:
        if not gid.strip() or (umo and not umo.startswith(f"{pid}:GroupMessage:")):
            return ""
        return f"{pid}:GroupMessage:{gid}"
    prefix = f"{pid}:FriendMessage:"
    if umo.startswith(prefix) and umo[len(prefix) :].strip():
        return umo
    return ""


def session_umo(event: Any) -> str:
    return session_key(event)
