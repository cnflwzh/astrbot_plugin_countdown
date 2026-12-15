from countdown.session import group_id, session_key


class _Msg:
    def __init__(self, group: str):
        self.group_id = group


class _Event:
    def __init__(self, *, platform="bot-qq", group="123456", umo="bot-qq:GroupMessage:123456_999"):
        self.unified_msg_origin = umo
        self.message_obj = _Msg(group)
        self._platform = platform
        self._group = group

    def get_platform_id(self):
        return self._platform

    def get_platform_name(self):
        return "aiocqhttp"

    def get_group_id(self):
        return self._group


def test_session_key_uses_group_not_unique_session():
    event = _Event()
    assert session_key(event) == "bot-qq:GroupMessage:123456"
    assert group_id(event) == "123456"


def test_private_session_falls_back_to_umo():
    event = _Event(group="", umo="bot-qq:FriendMessage:10001")
    event.message_obj.group_id = ""
    assert session_key(event) == "bot-qq:FriendMessage:10001"


def test_topic_is_shared_by_members_but_not_by_other_topics_or_bots():
    def topic(bot, thread, uid):
        gid = f"-100456#{thread}"
        event = _Event(platform=bot, group=gid, umo=f"{bot}:GroupMessage:{uid}_{gid}")
        event.get_platform_name = lambda: "telegram"
        return session_key(event)

    key = topic("tg", 7, 11)
    assert key == "tg:GroupMessage:-100456#7"
    assert key == topic("tg", 7, 22)
    assert key != topic("tg", 8, 11)
    assert key != topic("tg2", 7, 11)


def test_missing_or_conflicting_instance_cannot_fall_back_to_shared_key():
    assert not session_key(_Event(platform=""))
    assert not session_key(_Event(group="", umo="other:FriendMessage:1"))
    assert not session_key(_Event(group="", umo="bot-qq:GroupMessage:1"))
    assert not session_key(_Event(group="123", umo="bot-qq:FriendMessage:1"))
