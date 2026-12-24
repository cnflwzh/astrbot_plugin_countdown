"""QQ Official routing for AstrBot 4.30.5. Keep adapter-specific state local to one send."""

from __future__ import annotations

import asyncio
from copy import copy
from typing import Any

from .models import SessionState
from .parse import ParseError


def account(adapter: Any) -> str:
    """Return the configured public AppID, never a token or an instance-name fallback."""
    value = getattr(adapter, "appid", None)
    return str(value).strip() if type(value) in (str, int) and value else ""


def inbound_route(event: Any, adapter: Any, session: SessionState) -> tuple[str, str]:
    """Verify a live inbound event against its client and target or reject the binding."""
    app = account(adapter)
    client = getattr(adapter, "client", None)
    if not app or client is None or getattr(event, "bot", None) is not client:
        raise ParseError("无法核实 QQ 官方机器人账号，请检查平台实例及 AppID。")
    target = session.key.split(":", 2)[2]
    raw = getattr(event.message_obj, "raw_message", None)
    group = str(getattr(raw, "group_openid", "") or "")
    channel = str(getattr(raw, "channel_id", "") or "")
    cached = getattr(adapter, "_session_scene", {}).get(target)
    if not session.is_group:
        scene = "friend" if cached == "friend" and str(event.get_sender_id()) == target else ""
    elif group == target and not channel:
        scene = "group"
    elif channel == target and not group:
        scene = "channel"
    else:
        scene = ""
    if not scene or cached not in (None, scene):
        raise ParseError("无法确认 QQ 群或频道，请在原会话直接发送指令。")
    return app, scene


def validate_route(adapter: Any, session: SessionState) -> tuple[str, str | None]:
    """Return the verified destination and optional reply context, or raise ValueError."""
    target = session.key.split(":", 2)[2]
    scene = session.qq_scene
    if not session.qq_appid:
        raise ValueError("legacy QQ session: confirm original account with /cd bind")
    if session.qq_appid != account(adapter):
        raise ValueError("unbound or changed AppID")
    if scene not in (("group", "channel") if session.is_group else ("friend",)):
        raise ValueError("invalid scene")
    if session.is_group and "_" in target:
        # This adapter strips everything before the last underscore for unique sessions.
        raise ValueError("ambiguous QQ destination")
    scenes = getattr(adapter, "_session_scene", None)
    ids = getattr(adapter, "_session_last_message_id", None)
    if not isinstance(scenes, dict) or not isinstance(ids, dict):
        raise ValueError("unsupported QQ adapter")
    if scenes.get(target) not in (None, scene):
        raise ValueError("conflicting live QQ scene")
    proactive = scene == "friend" or (
        scene == "group" and getattr(adapter, "_allow_group_proactive_send", False) is True
    )
    reply_id = None if proactive else ids.get(target)
    if not proactive and (scenes.get(target) != scene or not reply_id):
        raise ValueError("waiting for live QQ reply context")

    if getattr(adapter, "client", None) is None or not callable(
        getattr(adapter, "send_by_session", None)
    ):
        raise ValueError("QQ client not ready")
    return target, reply_id


def prepare_sender(adapter: Any, session: SessionState):
    """Return an isolated adapter. Raise ValueError before any unsafe send."""
    target, reply_id = validate_route(adapter, session)
    # Never overwrite the shared adapter's scene, policy, or message IDs. Incoming
    # messages must not be mistaken for the receipt of this particular invocation.
    sender = copy(adapter)
    if sender is adapter:
        raise ValueError("adapter cannot isolate receipts")
    sender._session_scene = {target: session.qq_scene}
    sender._session_last_message_id = {target: reply_id} if reply_id else {}
    return sender


async def send_confirmed(sender: Any, address: Any, chain: Any) -> bool | None:
    """True for a fresh QQ receipt, False for explicit refusal, None for unknown outcome."""
    target = address.session_id
    before = sender._session_last_message_id.get(target)
    result = await asyncio.wait_for(sender.send_by_session(address, chain), timeout=30)
    receipt = sender._session_last_message_id.get(target)
    if isinstance(receipt, str) and receipt.strip() and receipt != before:
        return True
    return False if result is False else None
