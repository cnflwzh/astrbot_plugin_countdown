import asyncio
from types import SimpleNamespace

import pytest

from countdown.models import SessionState
from countdown.parse import ParseError
from countdown.qq_delivery import inbound_route, prepare_sender, send_confirmed
from countdown.store import JsonStore


class Adapter:
    appid = "42"
    _allow_group_proactive_send = True

    def __init__(self):
        self.client = object()
        self._session_scene = {}
        self._session_last_message_id = {}

    async def send_by_session(self, address, chain):
        if chain:
            self._session_last_message_id[address.session_id] = "receipt"
        # AstrBot returns None both on a silent skip and after a successful send.


def session():
    key = "bot:GroupMessage:abc"
    return SessionState(key, key, "bot", group_id="abc", platform_type="qq_official")


def test_confirmed_group_survives_restart_without_shared_cache(tmp_path):
    adapter = Adapter()
    original = session()
    event = SimpleNamespace(
        bot=adapter.client,
        message_obj=SimpleNamespace(raw_message=SimpleNamespace(group_openid="abc")),
    )
    original.qq_appid, original.qq_scene = inbound_route(event, adapter, original)
    store = JsonStore(tmp_path / "data.json")
    store.data.sessions[original.key] = original
    store.save()
    store.load()
    fresh = Adapter()
    sender = prepare_sender(fresh, store.get_session(original.key))
    assert sender._session_scene == {"abc": "group"}
    assert fresh._session_scene == {}
    address = SimpleNamespace(session_id="abc")
    fresh._session_last_message_id["abc"] = "concurrent inbound"
    assert asyncio.run(send_confirmed(sender, address, False)) is None
    assert asyncio.run(send_confirmed(sender, address, True)) is True
    assert fresh._session_last_message_id["abc"] == "concurrent inbound"


def test_legacy_conflicting_account_and_channel_fail_closed():
    adapter = Adapter()
    state = session()
    with pytest.raises(ValueError):
        prepare_sender(adapter, state)
    state.qq_appid, state.qq_scene = "43", "group"
    with pytest.raises(ValueError):
        prepare_sender(adapter, state)
    state.qq_appid = "42"
    adapter._session_scene["abc"] = "channel"
    with pytest.raises(ValueError):
        prepare_sender(adapter, state)
    state.qq_scene = "channel"
    with pytest.raises(ValueError):
        prepare_sender(adapter, state)
    adapter._session_last_message_id["abc"] = "reply"
    sender = prepare_sender(adapter, state)
    assert sender._session_scene == {"abc": "channel"}
    assert asyncio.run(send_confirmed(sender, SimpleNamespace(session_id="abc"), False)) is None


def test_binding_rejects_foreign_client_or_ambiguous_inbound():
    adapter = Adapter()
    raw = SimpleNamespace(group_openid="abc")
    event = SimpleNamespace(bot=object(), message_obj=SimpleNamespace(raw_message=raw))
    with pytest.raises(ParseError):
        inbound_route(event, adapter, session())
    event.bot = adapter.client
    raw.channel_id = "abc"
    with pytest.raises(ParseError):
        inbound_route(event, adapter, session())
