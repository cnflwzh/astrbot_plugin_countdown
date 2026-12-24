from __future__ import annotations

import asyncio
import inspect
import math
import re
import sys
from dataclasses import replace
from datetime import datetime
from pathlib import Path

_PLUGIN_DIR = str(Path(__file__).resolve().parent)
if _PLUGIN_DIR not in sys.path:
    sys.path.insert(0, _PLUGIN_DIR)

# AstrBot reloads plugins in the same process. Drop cached submodules so a
# newly extracted countdown/*.py is imported instead of the previous version.
for _mod in list(sys.modules):
    if _mod == "countdown" or _mod.startswith("countdown."):
        del sys.modules[_mod]

import astrbot.api.message_components as Comp
from astrbot.api import AstrBotConfig, logger
from astrbot.api.event import AstrMessageEvent, MessageChain, filter
from astrbot.api.star import Context, Star, register

from countdown.delivery import finish_broadcast, send_reminders
from countdown.logic import (
    clock_label,
    expired_countdowns,
    find_task,
    should_broadcast,
    should_pre_remind,
    tasks_for_broadcast,
)

try:
    from countdown.logic import should_due_remind
except ImportError:

    def should_due_remind(task, now):
        if not getattr(task, "enabled", True) or getattr(task, "mode", "") != "countdown":
            return False
        if not getattr(task, "has_time", False) or getattr(task, "due_reminded", False):
            return False
        return now >= task.target_datetime()


from countdown.models import SessionState, Task
from countdown.operations import create_task, edit_task
from countdown.parse import (
    ParsedDate,
    ParseError,
    format_clock,
    join_name,
    parse_add_args,
    parse_add_fields,
    parse_clock,
    parse_command,
    parse_edit_args,
    resolve_timezone,
)
from countdown.perms import can_manage, can_query
from countdown.render import (
    build_render_items,
    header_context,
    is_due,
    preserve_newlines,
    render_template,
    task_context,
    task_delta_days,
)
from countdown.session import (
    group_id,
    is_group_message,
    platform_id,
    platform_name,
    sender_id,
    session_key,
)
from countdown.store import JsonStore
from countdown.ticker import DailyTicker

HELP_TEXT = """【倒计时】各会话独立 · 也可用 /cd

添加
  /倒计时 添加 <名称> <日期> [模板]
  /倒计时 添加 《Dota3》 2060-01-31 距离《{name}》发售还有{days}天
  /倒计时 添加 《明日方舟：终末地》前瞻 2026年8月21日19:30
  /倒计时 正计时 <名称> <日期> [模板]
  /倒计时 正计时 开服 2024-06-01 {name}已经过去{days}天

管理
  /倒计时 列表
  /倒计时 查询 [文字]
  /倒计时 开关 <序号或名称>
  /倒计时 删除 <序号或名称>
  /倒计时 改 <序号或名称> 名称|日期|模板|开关 <值>
  /倒计时 时间 [HH:MM]
  /倒计时 开启 / 关闭
  /cd bind（QQ 官方旧会话由管理员确认绑定）
  /倒计时 帮助

日期支持 2026-12-31、2026年12月31日、12月31日，也可写成 2026-12-31 18:00 或 2026年8月21日19:30。
名称可用引号或《书名号》，书名号后面的说明会算进名称。

标题占位符：{year} {month} {day} {weekday} {today} {today_iso}
条目占位符：{name} {days} {hours} {minutes} {remain} {target} {target_time} {mode}
仅写日期的任务到期当天改成「{name}就在今天！」。带时刻的任务会按剩余时间播报，正点前 10 分钟提醒一次，到点再提醒一次。"""


def _data_dir() -> Path:
    try:
        from astrbot.api.star import StarTools

        return Path(str(StarTools.get_data_dir("astrbot_plugin_countdown")))
    except Exception:
        try:
            from astrbot.core.utils.astrbot_path import get_astrbot_data_path

            return Path(get_astrbot_data_path()) / "plugin_data" / "astrbot_plugin_countdown"
        except Exception:
            return Path("data") / "plugin_data" / "astrbot_plugin_countdown"


@register(
    "astrbot_plugin_countdown",
    "cnflwzh",
    "事件倒计时与正计时记录，支持图片卡片、每日汇总、到点提醒和自然语言管理",
    "1.5.0",
)
class CountdownPlugin(Star):
    def __init__(self, context: Context, config: AstrBotConfig | None = None):
        super().__init__(context)
        self.config = config or {}
        self.store = JsonStore(_data_dir() / "data.json")
        self.store.load()
        self._ticker = DailyTicker(self._on_tick)
        self._broadcast_lock = asyncio.Lock()
        self._card_lock = asyncio.Lock()
        self._last_card = {}
        self._qq_retry_at = {}
        self._qq_refusals = {}
        try:
            self._render_parameters = set(inspect.signature(build_render_items).parameters)
        except (TypeError, ValueError):
            self._render_parameters = set(self._templates()) - {"countdown_time_template"}

    async def initialize(self):
        self._ticker.start()
        self._sync_skill_for_sandbox()
        logger.info("astrbot_plugin_countdown initialized (llm tools + skill)")

    def _sync_skill_for_sandbox(self) -> None:
        """Copy the bundled Skill into data/skills so Shipyard can sync it."""
        src = Path(_PLUGIN_DIR) / "skills" / "countdown-manager" / "SKILL.md"
        if not src.exists():
            return
        try:
            from astrbot.core.utils.astrbot_path import get_astrbot_data_path

            dest_dir = Path(get_astrbot_data_path()) / "skills" / "countdown-manager"
        except Exception:
            dest_dir = Path("data") / "skills" / "countdown-manager"
        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest = dest_dir / "SKILL.md"
            dest.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
            logger.info("synced countdown-manager skill to %s", dest)
        except Exception:
            logger.exception("failed to sync countdown-manager skill for sandbox")

    async def terminate(self):
        await self._ticker.stop()
        logger.info("astrbot_plugin_countdown terminated")

    def _cfg(self, key: str, default=None):
        try:
            value = self.config.get(key, default)
        except Exception:
            return default
        return default if value is None else value

    def _now(self) -> datetime:
        tz = resolve_timezone(str(self._cfg("timezone", "Asia/Shanghai") or "Asia/Shanghai"))
        return datetime.now(tz).replace(tzinfo=None)

    def _templates(self) -> dict[str, str]:
        return {
            "header_template": str(
                self._cfg("header_template", "今天是{year}年{month}月{day}日。") or ""
            ),
            "countdown_template": str(
                self._cfg("countdown_item_template", "距离{name}还有{days}天") or ""
            ),
            "countup_template": str(
                self._cfg("countup_item_template", "{name}已经过去{days}天") or ""
            ),
            "today_template": str(self._cfg("today_item_template", "{name}就在今天！") or ""),
            "countdown_time_template": str(
                self._cfg("countdown_time_template", "距离{name}还有{remain}") or ""
            ),
            "item_prefix": str(self._cfg("item_prefix", "- ") or ""),
        }

    def _adapter(self, session: SessionState):
        instances = self.context.platform_manager.platform_insts
        matches = [inst for inst in instances if inst.meta().id == session.platform_id]
        if len(matches) == 1 and matches[0].meta().name == session.platform_type:
            return matches[0]
        return None

    def _require_session(
        self, event: AstrMessageEvent, *, create: bool = False, bind: bool = False
    ) -> SessionState:
        """Resolve the current address. Read-only requests never register empty sessions."""
        adapter = platform_name(event)
        if adapter not in {"aiocqhttp", "telegram", "qq_official", "discord", "lark"}:
            raise ParseError("当前消息平台暂不支持倒计时。")
        if not is_group_message(event) and not bool(self._cfg("allow_private", True)):
            raise ParseError("当前未开启私聊使用。可在插件配置中打开「允许私聊使用」。")
        key = session_key(event)
        if not key:
            raise ParseError("无法识别当前会话，未读取或修改任务。")
        existing = self.store.get_session(key)
        if existing is not None:
            if existing.platform_type != adapter:
                raise ParseError("平台实例 ID 已被其他渠道使用，请为机器人设置独立 ID。")
        identity = dict(
            umo=key,
            platform_id=platform_id(event),
            group_id=group_id(event),
            is_group=is_group_message(event),
            platform_type=adapter,
        )
        session = existing or SessionState(key=key, **identity)
        if adapter == "qq_official":
            from countdown.qq_delivery import inbound_route

            app, scene = inbound_route(event, self._adapter(session), session)
            if existing and not existing.qq_appid:
                if not bind:
                    raise ParseError(
                        "旧 QQ 会话尚未绑定。管理员确认是原机器人及原群或频道后，请发送 /cd bind。"
                    )

                def apply():
                    existing.qq_appid = app
                    existing.qq_scene = scene

                self.store.mutate(apply)
                self._qq_retry_at.pop(key, None)
            elif existing and (existing.qq_appid, existing.qq_scene) != (app, scene):
                raise ParseError("QQ 账号或场景与原绑定不同，请使用独立的平台实例 ID。")
            elif not existing:
                session.qq_appid, session.qq_scene = app, scene
        if create and not existing:
            return self.store.ensure_session(
                key, **identity, qq_appid=session.qq_appid, qq_scene=session.qq_scene
            )
        return session

    def _push_enabled(self, session: SessionState) -> bool:
        if not session.is_group and not self._cfg("allow_private", True):
            return False
        return session.platform_type != "qq_official" or bool(self._cfg("qq_official_push", False))

    def _assert_manage(self, event: AstrMessageEvent) -> None:
        if can_manage(
            event,
            context=self.context,
            mode=str(self._cfg("manage_permission", "astrbot_admin")),
            plugin_admin_ids=self._cfg("plugin_admin_ids", []) or [],
        ):
            return
        raise ParseError(
            "只有管理员可以执行该操作。请在仪表盘「配置 -> 其他配置 -> 管理员 ID」中添加，"
            "或在本插件配置里调整权限模式 / 额外管理员。"
        )

    def _assert_query(self, event: AstrMessageEvent) -> None:
        if can_query(
            event,
            context=self.context,
            allow_all=bool(self._cfg("allow_query_all", True)),
            mode=str(self._cfg("manage_permission", "astrbot_admin")),
            plugin_admin_ids=self._cfg("plugin_admin_ids", []) or [],
        ):
            return
        raise ParseError("只有管理员可以查询倒计时。")

    def _payload(self, tasks: list[Task], now: datetime, source_tasks: list[Task] | None = None):
        kwargs = self._templates()
        if source_tasks is not None:
            kwargs["source_tasks"] = source_tasks
        kwargs = {key: value for key, value in kwargs.items() if key in self._render_parameters}
        return build_render_items(tasks, now, **kwargs)

    def _render(self, tasks: list[Task], now: datetime) -> str:
        return self._payload(tasks, now)[1]

    def _llm_tools_on(self) -> bool:
        return bool(self._cfg("enable_llm_tools", True))

    def _format_list(self, session, now: datetime) -> str:
        if not session.tasks:
            return "还没有任务。示例：/cd add 跨年 12月31日 23:59"
        default_time = str(self._cfg("broadcast_time", "09:00") or "09:00")
        status = "已开启" if session.broadcast_enabled else "已关闭"
        if not self._push_enabled(session):
            status = "QQ 官方主动推送未开启"
        lines = [
            f"本会话共 {len(session.tasks)} 个任务，每日 {clock_label(session, default_time)} 播报（{status}）",
            "",
        ]
        if session.qq_pending:
            lines.append(
                "QQ 回执待核实："
                + "、".join(session.qq_pending)
                + "。确认未收到后，管理员可用 /cd retry <标识>。"
            )
        for index, task in enumerate(session.tasks, start=1):
            days = task_delta_days(task, now)
            kind = "倒计时" if task.mode == "countdown" else "正计时"
            paused = "（已停用）" if not task.enabled else ""
            if task.mode == "countdown":
                if days < 0:
                    extra = "已过期"
                elif is_due(task, now):
                    extra = "已到时间" if task.has_time else "就在今天"
                else:
                    extra = f"还有 {task_context(task, now)['remain']}"
            else:
                extra = f"已过 {max(0, days)} 天"
            when = task.target_date().isoformat()
            if task.has_time:
                when = f"{when} {task.target_datetime().strftime('%H:%M')}"
            lines.append(f"{index}. [{kind}] {task.name} → {when} {extra}{paused}")
        return "\n".join(lines)

    async def _render_card(self, key: str, now: datetime, items) -> Path | None:
        if not bool(self._cfg("send_image", True)):
            return None
        try:
            from countdown.card import card_path, render_card

            ctx = header_context(now)
            path = card_path(_data_dir() / "cards", key)
            async with self._card_lock:
                signature = (now.date(), items)
                if self._last_card.get(key) == signature and path.is_file():
                    return path
                rendered = await asyncio.to_thread(
                    render_card,
                    path,
                    header=str(ctx.get("today") or ""),
                    weekday=str(ctx.get("weekday") or ""),
                    items=items,
                )
                if len(self._last_card) >= 16:
                    self._last_card.pop(next(iter(self._last_card)))
                self._last_card[key] = signature
                return rendered
        except Exception:
            logger.exception("failed to render countdown card")
            return None

    def _reply(self, event: AstrMessageEvent, text: str):
        return event.plain_result(preserve_newlines(text))

    def _build_chain(
        self, text: str, *, at_all: bool = False, image: Path | None = None
    ) -> MessageChain:
        parts = []
        if at_all:
            parts.append(Comp.At(qq="all"))
        if image is not None:
            parts.append(Comp.Image.fromFileSystem(str(image)))
        else:
            parts.append(Comp.Plain(preserve_newlines(text)))
        chain = MessageChain()
        chain.chain = parts
        return chain

    @filter.command("倒计时", alias={"cd", "countdown"})
    async def countdown_cmd(self, event: AstrMessageEvent, message: str = ""):
        """按会话隔离的倒计时 / 正计时。发送 /倒计时 帮助 查看用法。"""
        try:
            raw = (event.message_str or "").strip()
            if platform_name(event) == "telegram":
                raw = re.sub(r"^(/?(?:cd|countdown))@\w+(?=\s|$)", r"\1", raw, flags=re.I)
            extra = (message or "").strip()
            if extra and extra not in raw:
                raw = f"{raw} {extra}".strip()
            parsed = parse_command(raw)
            handler = {
                "add": self._cmd_add,
                "countup": self._cmd_countup,
                "list": self._cmd_list,
                "delete": self._cmd_delete,
                "edit": self._cmd_edit,
                "query": self._cmd_query,
                "time": self._cmd_time,
                "toggle": self._cmd_toggle,
                "enable": self._cmd_enable,
                "disable": self._cmd_disable,
                "help": self._cmd_help,
                "bind": self._cmd_qq_control,
                "retry": self._cmd_qq_control,
            }[parsed.sub]
            if parsed.sub in {"bind", "retry"}:
                parsed.tokens.insert(0, parsed.sub)
            async for result in handler(event, parsed.tokens):
                yield result
        except ParseError as exc:
            yield self._reply(event, str(exc))
        except Exception:
            logger.exception("countdown command failed")
            yield self._reply(event, "处理指令时出错，请查看日志。")

    async def _cmd_qq_control(self, event: AstrMessageEvent, tokens: list[str]):
        self._assert_manage(event)
        if platform_name(event) != "qq_official":
            raise ParseError("仅 QQ 官方会话需要此操作。")
        if self._cfg("manage_permission", "astrbot_admin").strip().lower() == "all":
            from countdown.perms import is_astrbot_admin

            if not is_astrbot_admin(event, self.context):
                raise ParseError("全员管理模式下仅 AstrBot 管理员可绑定或解除重发保护。")
        if tokens == ["bind"]:
            session = self._require_session(event, bind=True)
            if not self.store.get_session(session.key):
                raise ParseError("暂无旧会话，新建任务时会自动绑定。")
            yield self._reply(
                event, f"已确认当前 QQ 会话绑定（{session.qq_scene}）。请用 /cd list 核对任务。"
            )
            return
        if len(tokens) != 2 or tokens[0] != "retry":
            raise ParseError("用法：/cd bind 或 /cd retry <待核实标识>")
        session = self._require_session(event)
        slot = tokens[1]
        if self._broadcast_lock.locked() or slot not in session.qq_pending:
            raise ParseError("正在处理播报或标识无效，请稍后用 /cd list 核对。")
        self.store.mutate(
            lambda: setattr(
                session, "qq_pending", {k: v for k, v in session.qq_pending.items() if k != slot}
            )
        )
        yield self._reply(event, "已解除该项重发保护，仅在仍符合提醒条件时重试。")

    async def _cmd_help(self, event: AstrMessageEvent, _tokens: list[str]):
        yield self._reply(event, HELP_TEXT)

    @filter.llm_tool(name="countdown_add")
    async def countdown_add(
        self,
        event: AstrMessageEvent,
        name: str,
        date: str,
        mode: str = "countdown",
        template: str = "",
    ):
        """在当前会话添加一条倒计时或正计时任务。

        Args:
            name(string): 任务名称，例如 《明日方舟：终末地》前瞻
            date(string): 目标日期或日期时间，例如 2026-08-21 或 2026年8月21日19:30
            mode(string): countdown 表示倒计时，countup 表示正计时，默认 countdown
            template(string): 可选播报句式，可用 {name} {days} {remain} {target}
        """
        if not self._llm_tools_on():
            return "倒计时工具已关闭。请在插件配置打开 enable_llm_tools。"
        try:
            if not can_manage(
                event,
                context=self.context,
                mode=str(self._cfg("manage_permission", "astrbot_admin")),
                plugin_admin_ids=self._cfg("plugin_admin_ids", []) or [],
            ):
                return "没有权限添加任务。需要 AstrBot 管理员或插件配置允许的管理员。"
            kind = (mode or "countdown").strip().lower()
            if kind in {"countup", "up", "正计时"}:
                kind = "countup"
            elif kind in {"countdown", "倒计时"}:
                kind = "countdown"
            else:
                return "模式应为 countdown 或 countup。"
            now = self._now()
            fields = parse_add_fields(
                name, date, template, now.date(), future_md=kind == "countdown"
            )
            text = self._create_task_text(event, *fields, mode=kind, now=now)
            return text
        except ParseError as exc:
            return str(exc)
        except Exception:
            logger.exception("countdown_add tool failed")
            return "添加结果未确认，请先查看列表，避免重复添加。"

    @filter.llm_tool(name="countdown_list")
    async def countdown_list(self, event: AstrMessageEvent):
        """列出当前会话的全部倒计时和正计时，含序号、日期和剩余时间。"""
        if not self._llm_tools_on():
            return "倒计时工具已关闭。请在插件配置打开 enable_llm_tools。"
        try:
            if not can_query(
                event,
                context=self.context,
                allow_all=bool(self._cfg("allow_query_all", True)),
                mode=str(self._cfg("manage_permission", "astrbot_admin")),
                plugin_admin_ids=self._cfg("plugin_admin_ids", []) or [],
            ):
                return "没有权限查看倒计时。"
            return self._format_list(self._require_session(event), self._now())
        except ParseError as exc:
            return str(exc)

    @filter.llm_tool(name="countdown_query")
    async def countdown_query(self, event: AstrMessageEvent):
        """向当前会话发送倒计时卡片，并返回文字摘要。"""
        if not self._llm_tools_on():
            return "倒计时工具已关闭。请在插件配置打开 enable_llm_tools。"
        try:
            if not can_query(
                event,
                context=self.context,
                allow_all=bool(self._cfg("allow_query_all", True)),
                mode=str(self._cfg("manage_permission", "astrbot_admin")),
                plugin_admin_ids=self._cfg("plugin_admin_ids", []) or [],
            ):
                return "没有权限查询倒计时。"
            session = self._require_session(event)
            now = self._now()
            tasks = tasks_for_broadcast(session, now)
            if not tasks:
                return "暂无可播报的任务。用 /cd list 查看全部任务和停用状态。"
            _header, text, items = self._payload(tasks, now, source_tasks=session.tasks)
            image = await self._render_card(session.key, now, items)
            if image is not None:
                try:
                    if await event.send(event.image_result(str(image))) is not False:
                        return f"已提交卡片，以下摘要仅供参考：\n{text}"
                except Exception:
                    logger.exception("countdown card delivery failed")
            return f"请用文字回复：\n{text}"
        except ParseError as exc:
            return str(exc)

    @filter.llm_tool(name="countdown_delete")
    async def countdown_delete(self, event: AstrMessageEvent, target: str):
        """删除当前会话的一条倒计时或正计时。

        Args:
            target(string): 列表序号或任务名称，例如 1 或 《Dota3》
        """
        if not self._llm_tools_on():
            return "倒计时工具已关闭。请在插件配置打开 enable_llm_tools。"
        try:
            if not can_manage(
                event,
                context=self.context,
                mode=str(self._cfg("manage_permission", "astrbot_admin")),
                plugin_admin_ids=self._cfg("plugin_admin_ids", []) or [],
            ):
                return "没有权限删除任务。"
            session = self._require_session(event)
            task = find_task(session, target.strip())
            if task is None:
                return "没有找到对应任务，请先 countdown_list 查看序号。"
            name = task.name
            self.store.remove_task(session, task)
            text = f"已删除任务「{name}」。"
            return text
        except ParseError as exc:
            return str(exc)

    @filter.llm_tool(name="countdown_edit")
    async def countdown_edit(self, event: AstrMessageEvent, target: str, field: str, value: str):
        """修改当前会话已有任务的名称、日期、模板或开关。

        Args:
            target(string): 列表序号或任务名称
            field(string): name、date、template 或 enabled
            value(string): 新值。date 用 2026-08-21 或 2026年8月21日19:30；enabled 用 开 或 关
        """
        if not self._llm_tools_on():
            return "倒计时工具已关闭。请在插件配置打开 enable_llm_tools。"
        try:
            if not can_manage(
                event,
                context=self.context,
                mode=str(self._cfg("manage_permission", "astrbot_admin")),
                plugin_admin_ids=self._cfg("plugin_admin_ids", []) or [],
            ):
                return "没有权限修改任务。"
            text = self._edit_task_text(event, [target, field, value])
            return text
        except ParseError as exc:
            return str(exc)

    async def _cmd_add(self, event: AstrMessageEvent, tokens: list[str]):
        self._assert_manage(event)
        async for result in self._add_task(event, tokens, mode="countdown"):
            yield result

    async def _cmd_countup(self, event: AstrMessageEvent, tokens: list[str]):
        self._assert_manage(event)
        async for result in self._add_task(event, tokens, mode="countup"):
            yield result

    async def _add_task(self, event: AstrMessageEvent, tokens: list[str], *, mode: str):
        yield self._reply(event, self._add_task_text(event, tokens, mode=mode))

    def _add_task_text(self, event: AstrMessageEvent, tokens: list[str], *, mode: str) -> str:
        now = self._now()
        fields = parse_add_args(
            tokens,
            now.date(),
            future_md=(mode == "countdown"),
        )
        return self._create_task_text(event, *fields, mode=mode, now=now)

    def _create_task_text(
        self,
        event: AstrMessageEvent,
        name: str,
        parsed_date: ParsedDate,
        template: str,
        *,
        mode: str,
        now: datetime,
    ) -> str:
        session = self._require_session(event, create=True)
        task = create_task(
            self.store,
            session,
            name=name,
            mode=mode,  # type: ignore[arg-type]
            parsed_date=parsed_date,
            template=template,
            created_by=sender_id(event),
            now=now,
            limit=int(self._cfg("max_tasks_per_group", 30) or 30),
        )
        preview = self._render([task], now)
        kind = "倒计时" if mode == "countdown" else "正计时"
        extra = ""
        if not self._push_enabled(session):
            extra = "\nQQ 官方主动推送未开启，请用 /cd query 手动查看。"
        elif mode == "countdown" and parsed_date.has_time:
            minutes = int(self._cfg("pre_remind_minutes", 10))
            if minutes > 0:
                extra = (
                    f"\n将在 {parsed_date.value.strftime('%H:%M')} 前 {minutes} 分钟提醒一次，"
                    "到点再提醒一次。"
                )
            else:
                extra = f"\n将在 {parsed_date.value.strftime('%H:%M')} 到点提醒一次。"
        return f"已添加{kind}任务（序号 {len(session.tasks)}）：\n{preview}{extra}"

    async def _cmd_list(self, event: AstrMessageEvent, _tokens: list[str]):
        self._assert_query(event)
        session = self._require_session(event)
        yield self._reply(event, self._format_list(session, self._now()))

    async def _cmd_delete(self, event: AstrMessageEvent, tokens: list[str]):
        self._assert_manage(event)
        if not tokens:
            raise ParseError("用法：/倒计时 删除 <序号或名称>")
        session = self._require_session(event)
        task = find_task(session, join_name(tokens))
        if task is None:
            raise ParseError("没有找到对应任务，先用 /倒计时 列表 查看序号。")
        self.store.remove_task(session, task)
        yield self._reply(event, f"已删除任务「{task.name}」。")

    async def _cmd_edit(self, event: AstrMessageEvent, tokens: list[str]):
        self._assert_manage(event)
        yield self._reply(event, self._edit_task_text(event, tokens))

    def _edit_task_text(self, event: AstrMessageEvent, tokens: list[str]) -> str:
        target, field, value = parse_edit_args(tokens)
        session = self._require_session(event)
        now = self._now()
        task = edit_task(self.store, session, target=target, field=field, value=value, now=now)
        return f"已更新任务「{task.name}」。\n{self._render([task], now)}"

    async def _cmd_query(self, event: AstrMessageEvent, tokens: list[str]):
        if tokens and (len(tokens) != 1 or tokens[0].lower() not in {"文字", "文本", "text"}):
            raise ParseError("用法：/倒计时 查询 或 /cd query text")
        self._assert_query(event)
        session = self._require_session(event)
        now = self._now()
        tasks = tasks_for_broadcast(session, now)
        if not tasks:
            yield self._reply(event, "暂无可播报的任务。用 /cd list 查看全部任务和停用状态。")
            return
        _header, text, items = self._payload(tasks, now, source_tasks=session.tasks)
        image = None if tokens else await self._render_card(session.key, now, items)
        if image is not None:
            yield event.image_result(str(image))
            return
        yield self._reply(event, text)

    async def _cmd_time(self, event: AstrMessageEvent, tokens: list[str]):
        if tokens:
            self._assert_manage(event)
        else:
            self._assert_query(event)
        if len(tokens) > 1:
            raise ParseError("用法：/cd time 21:30 或 /cd time 默认")
        session = self._require_session(event, create=bool(tokens))
        default_time = str(self._cfg("broadcast_time", "09:00") or "09:00")
        if not tokens:
            source = "本会话自定义" if session.broadcast_time else "插件默认"
            if not session.broadcast_enabled:
                source += "，每日播报已关闭"
            if not self._push_enabled(session):
                source += "，QQ 官方主动推送未开启"
            yield self._reply(
                event,
                f"本会话每日播报时间：{clock_label(session, default_time)}（{source}）\n"
                "管理员可用 /倒计时 时间 21:30 修改，或发送 /倒计时 时间 默认 恢复。",
            )
            return
        raw = tokens[0]
        if raw in {"默认", "default", "reset"}:

            def reset():
                session.broadcast_time = None

            self.store.mutate(reset)
            yield self._reply(event, f"已恢复为插件默认播报时间 {default_time}。")
            return
        hour, minute = parse_clock(raw)
        clock = format_clock(hour, minute)

        def apply():
            session.broadcast_time = clock

        self.store.mutate(apply)
        yield self._reply(event, f"已将本会话每日播报时间设为 {clock}。")

    async def _cmd_toggle(self, event: AstrMessageEvent, tokens: list[str]):
        self._assert_manage(event)
        if not tokens:
            raise ParseError("用法：/倒计时 开关 <序号或名称>")
        session = self._require_session(event)
        task = find_task(session, join_name(tokens))
        if task is None:
            raise ParseError("没有找到对应任务。")

        def apply():
            task.enabled = not task.enabled
            task.revision += 1

        self.store.mutate(apply)
        state = "启用" if task.enabled else "停用"
        yield self._reply(event, f"已{state}任务「{task.name}」。")

    async def _cmd_enable(self, event: AstrMessageEvent, _tokens: list[str]):
        self._assert_manage(event)
        session = self._require_session(event, create=True)

        def apply():
            session.broadcast_enabled = True

        self.store.mutate(apply)
        if not self._push_enabled(session):
            yield self._reply(event, "已保存每日播报设置。QQ 官方主动推送未开启，暂不会自动发送。")
            return
        yield self._reply(event, "已开启本会话每日播报。")

    async def _cmd_disable(self, event: AstrMessageEvent, _tokens: list[str]):
        self._assert_manage(event)
        session = self._require_session(event, create=True)

        def apply():
            session.broadcast_enabled = False

        self.store.mutate(apply)
        yield self._reply(event, "已关闭本会话每日播报。任务仍保留，可用 /倒计时 查询 手动查看。")

    def _qq_ready(self, session: SessionState) -> bool:
        if session.platform_type != "qq_official":
            return True
        from countdown.qq_delivery import validate_route

        now = asyncio.get_running_loop().time()
        if self._qq_retry_at.get(session.key, 0) > now:
            return False
        try:
            validate_route(self._adapter(session), session)
        except Exception as exc:
            self._qq_retry_at[session.key] = now + (30 if session.qq_appid else 3600)
            logger.warning("QQ countdown paused for %s: %s", session.key, exc)
            return False
        return True

    async def _on_tick(self, _wall: datetime) -> None:
        try:
            now = self._now()
            default_time = str(self._cfg("broadcast_time", "09:00") or "09:00")
            catch_up = int(self._cfg("catch_up_minutes", 10) or 0)
            cleanup = bool(self._cfg("cleanup_after_zero", True))
            async with self._broadcast_lock:
                cutoff = asyncio.get_running_loop().time() - 900
                self._qq_refusals = {k: v for k, v in self._qq_refusals.items() if v[1] > cutoff}
                sessions = [
                    s
                    for s in self.store.iter_sessions()
                    if s.tasks and self._push_enabled(s) and self._qq_ready(s)
                ]
                for session in sessions:
                    try:
                        await self._send_pre_reminds(session, now)
                        await self._send_due_reminds(session, now)
                    except Exception:
                        logger.exception("countdown reminders failed for %s", session.key)
                self._cleanup_overdue(sessions, now, cleanup)
                for session in sessions:
                    try:
                        if session.qq_pending.get("daily") == now.date().isoformat():
                            continue
                        if should_broadcast(
                            session,
                            now,
                            default_time=default_time,
                            catch_up_minutes=catch_up,
                        ):
                            await self._broadcast_session(session, now, cleanup=cleanup)
                    except Exception:
                        logger.exception("countdown broadcast failed for %s", session.key)
        except Exception:
            logger.exception("countdown tick failed")

    def _cleanup_overdue(self, sessions: list[SessionState], now: datetime, cleanup: bool) -> None:
        pending = []
        for session in sessions:
            overdue = expired_countdowns(
                session, now, cleanup_after_zero=cleanup, include_zero=False
            )
            if session.platform_type == "qq_official":
                # Never remove an unannounced date-only item on the following tick/day.
                overdue = [task for task in overdue if task.has_time and task.due_reminded]
            if not overdue:
                continue
            ids = {task.id for task in overdue}
            pending.append((session, ids))

        def apply():
            for session, ids in pending:
                session.tasks = [task for task in session.tasks if task.id not in ids]
                session.prune_qq_pending()

        if pending:
            self.store.mutate(apply)

    async def _send_scheduled(
        self, session: SessionState, chain: MessageChain, *, slot: str, occurrence: str
    ):
        """Confirm a scheduled send. An ambiguous QQ attempt stays fenced across restarts."""
        adapter = self._adapter(session)
        if adapter is None or not self._push_enabled(session):
            return False
        if session.platform_type != "qq_official":
            return await asyncio.wait_for(self.context.send_message(session.umo, chain), timeout=30)

        from countdown.qq_delivery import prepare_sender, send_confirmed

        if session.qq_pending.get(slot) == occurrence:
            return False
        retry_key = (session.key, slot, occurrence)
        clock = asyncio.get_running_loop().time
        failures, retry_at = self._qq_refusals.get(retry_key, (0, 0))
        if clock() < retry_at:
            return False
        from astrbot.core.platform.message_session import MessageSession

        address = MessageSession.from_str(session.umo)
        sender = prepare_sender(adapter, session)
        # Persist before the network call. Only the same transaction that marks the
        # reminder/broadcast successful may release a confirmed attempt.
        self.store.mutate(
            lambda: setattr(session, "qq_pending", {**session.qq_pending, slot: occurrence})
        )
        self._qq_refusals.pop(retry_key, None)
        result = await send_confirmed(sender, address, chain)
        if result is False:
            delay = min(900, 30 * 2 ** min(failures, 5))
            self._qq_refusals[retry_key] = (failures + 1, clock() + delay)
            self.store.mutate(
                lambda: setattr(
                    session,
                    "qq_pending",
                    {k: v for k, v in session.qq_pending.items() if k != slot},
                )
            )
        elif result is None:
            logger.warning(
                "QQ receipt unavailable for %s %s; automatic resend suspended", session.key, slot
            )
        return result is True

    async def _send_pre_reminds(self, session, now: datetime) -> None:
        minutes = int(self._cfg("pre_remind_minutes", 10))
        template = str(self._cfg("pre_remind_template", "{name}还有{minutes}分钟！") or "")

        async def send(task):
            ctx = task_context(task, now)
            ctx["minutes"] = max(1, math.ceil((task.target_datetime() - now).total_seconds() / 60))
            text = render_template(template, ctx)
            return await self._send_scheduled(
                session,
                self._build_chain(text),
                slot=f"pre_reminded-{task.id}",
                occurrence=task.target,
            )

        await send_reminders(
            self.store,
            session,
            flag="pre_reminded",
            is_pending=lambda task: (
                should_pre_remind(task, now, minutes=minutes)
                and session.qq_pending.get(f"pre_reminded-{task.id}") != task.target
            ),
            send=send,
        )

    async def _send_due_reminds(self, session, now: datetime) -> None:
        template = str(self._cfg("due_remind_template", "{name}到时间了！") or "")

        async def send(task):
            ctx = task_context(task, now)
            text = render_template(template, ctx)
            return await self._send_scheduled(
                session,
                self._build_chain(text),
                slot=f"due_reminded-{task.id}",
                occurrence=task.target,
            )

        await send_reminders(
            self.store,
            session,
            flag="due_reminded",
            is_pending=lambda task: (
                should_due_remind(task, now)
                and session.qq_pending.get(f"due_reminded-{task.id}") != task.target
            ),
            send=send,
        )

    async def _broadcast_session(self, session, now: datetime, *, cleanup: bool) -> None:
        tasks = [replace(task) for task in tasks_for_broadcast(session, now)]
        if not tasks:
            return
        _header, text, items = self._payload(tasks, now, source_tasks=session.tasks)
        clock = session.broadcast_time
        image = await self._render_card(session.key, now, items)
        # Rendering yields control. Do not publish a card invalidated by an edit.
        if (
            not session.broadcast_enabled
            or clock != session.broadcast_time
            or tasks != tasks_for_broadcast(session, now)
        ):
            return
        at_all = (
            session.is_group
            and session.platform_type == "aiocqhttp"
            and bool(self._cfg("at_all_on_zero", False))
            and any(is_due(task, now) for task in tasks)
        )
        try:
            result = await self._send_scheduled(
                session,
                self._build_chain(text, at_all=at_all, image=image),
                slot="daily",
                occurrence=now.date().isoformat(),
            )
        except Exception:
            logger.exception("failed to broadcast countdown to %s", session.umo)
            return
        if result is False:
            logger.warning("send_message returned False for %s", session.umo)
            return
        finish_broadcast(self.store, session, tasks, now, cleanup=cleanup)
