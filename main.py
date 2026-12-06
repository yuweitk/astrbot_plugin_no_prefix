"""免前缀指令：QQ 官方机器人开启「获取群内全部消息」后，群指令不用 @ 或 / 也能触发。

为什么要打补丁：
    AstrBot 的唤醒判定在 pipeline 的 waking_check 阶段完成，同一阶段就把「哪些处理器能被
    激活」算好了。等插件处理器拿到消息时，指令处理器早就被过滤出去了——那时候再把
    is_at_or_wake_command 置为 True 没有任何效果。所以这里在唤醒判定之前插一脚：
    消息看起来是已注册的指令，就先标成「已唤醒」，剩下的交给 AstrBot 原本的流程。

只放行「像指令」的消息：
    默认模式下普通聊天不会被放行，也就不会误触发大模型；需要让大模型也全量回应的，
    把 mode 改成 all。
"""

import re
import time

from astrbot.api import logger
from astrbot.api.event import AstrMessageEvent
from astrbot.api.star import Context, Star, register

# 指令名后面允许直接跟的标点，<指令>！ 也算指令
TRAILING_PUNCT = " \t\r\n!！?？。.~～,，、…:：;；"
# 句首可能是文字形式的 @某人，匹配指令前先摘掉
LEADING_AT = re.compile(r"^(?:@\S+\s+)+")
# 指令名缓存：插件可能随时被装卸，隔一会儿重新收集一次
NAME_CACHE_SECONDS = 30
_PATCH_MARK = "_no_prefix_patch"
_ACTIVE = None


def _collect_command_names() -> set[str]:
    """收集 AstrBot 里注册过的所有指令名（含别名和父指令）"""
    from astrbot.core.star.star_handler import EventType, star_handlers_registry

    names: set[str] = set()
    for handler in star_handlers_registry.get_handlers_by_event_type(
        EventType.AdapterMessageEvent
    ):
        for event_filter in handler.event_filters:
            getter = getattr(event_filter, "get_complete_command_names", None)
            if not callable(getter):
                continue
            try:
                names.update(str(name) for name in getter() if name)
            except Exception:
                continue
    return names


def looks_like_command(text: str, names: set[str], extra: set[str]) -> bool:
    """消息是不是以某个指令开头"""
    text = LEADING_AT.sub("", (text or "").strip())
    if not text:
        return False
    for name in names | extra:
        if not name:
            continue
        if text == name:
            return True
        if text.startswith(name):
            rest = text[len(name) :]
            # 「抽老婆」算，「抽老婆真好看」不算，避免把闲聊当成指令
            if not rest:
                return True
            if rest[0].isspace() or rest[0] in TRAILING_PUNCT:
                return True
    return False


async def _patched_process(self, event):
    """在唤醒判定之前，把该放行的消息标成已唤醒"""
    try:
        plugin = _ACTIVE
        if plugin is not None:
            plugin.mark_wake(event)
    except Exception:
        logger.debug("[免前缀] 唤醒补丁出错", exc_info=True)
    return await _ORIGINAL_PROCESS(self, event)


_ORIGINAL_PROCESS = None


@register(
    "astrbot_plugin_no_prefix",
    "yuweitk",
    "群指令免前缀触发（QQ 官方全量消息）",
    "1.0.0",
)
class NoPrefixPlugin(Star):
    def __init__(self, context: Context, config=None):
        super().__init__(context)
        self.config = config
        self._names_at = 0.0
        self._names: set[str] = set()
        self._install_patch()

    # ---------- 配置 ----------

    def _conf(self, key, default=None):
        if self.config is None:
            return default
        try:
            return self.config.get(key, default)
        except Exception:
            return default

    def _platforms(self) -> set[str]:
        raw = self._conf("platforms") or []
        if isinstance(raw, str):
            raw = [line for line in raw.splitlines() if line.strip()]
        return {str(item).strip() for item in raw if str(item).strip()}

    def _groups(self) -> set[str]:
        raw = self._conf("groups") or []
        if isinstance(raw, str):
            raw = [line for line in raw.splitlines() if line.strip()]
        return {str(item).strip() for item in raw if str(item).strip()}

    def _extra_commands(self) -> set[str]:
        raw = self._conf("extra_commands") or []
        if isinstance(raw, str):
            raw = [line.strip() for line in raw.split("\n")]
        return {str(item).strip() for item in raw if str(item).strip()}

    def _command_names(self) -> set[str]:
        now = time.monotonic()
        if now - self._names_at >= NAME_CACHE_SECONDS:
            try:
                self._names = _collect_command_names()
                self._names_at = now
            except Exception:
                logger.debug("[免前缀] 收集指令名失败", exc_info=True)
        return self._names

    # ---------- 判定 ----------

    def _group_allowed(self, event: AstrMessageEvent) -> bool:
        message_obj = getattr(event, "message_obj", None)
        gid = getattr(message_obj, "group_id", None)
        groups = self._groups()
        if gid is None:
            # 私聊
            return bool(self._conf("include_private", False)) and not groups
        return not groups or str(gid) in groups

    def mark_wake(self, event: AstrMessageEvent) -> None:
        """满足条件就把这条消息标成「已唤醒」"""
        if not self._conf("enabled", True):
            return
        if event.is_at_or_wake_command:
            return
        platforms = self._platforms()
        if platforms and event.get_platform_name() not in platforms:
            return
        if not self._group_allowed(event):
            return

        text = event.get_message_str() or ""
        mode = str(self._conf("mode", "command") or "command").lower()
        if mode == "all":
            hit = True
        else:
            hit = looks_like_command(
                text, self._command_names(), self._extra_commands()
            )
        if not hit:
            return

        event.is_at_or_wake_command = True
        event.set_extra("_no_prefix_wake", True)
        if self._conf("debug_log", False):
            logger.info(f"[免前缀] 放行：{text[:60]}")

    # ---------- 补丁 ----------

    def _install_patch(self) -> None:
        global _ACTIVE, _ORIGINAL_PROCESS
        try:
            from astrbot.core.pipeline.waking_check import stage as waking_stage
        except Exception:
            logger.error("[免前缀] 找不到唤醒判定阶段，插件无法生效", exc_info=True)
            return

        _ACTIVE = self
        cls = waking_stage.WakingCheckStage
        if getattr(cls, _PATCH_MARK, False):
            # 已经打过补丁（插件重载时会出现），只需更新配置来源
            logger.info("[免前缀] 唤醒补丁已存在，仅更新配置")
            return
        _ORIGINAL_PROCESS = cls.process
        cls.process = _patched_process
        setattr(cls, _PATCH_MARK, True)
        logger.info("[免前缀] 唤醒补丁已安装")

    def _remove_patch(self) -> None:
        global _ACTIVE
        if _ACTIVE is self:
            _ACTIVE = None
        try:
            from astrbot.core.pipeline.waking_check import stage as waking_stage

            cls = waking_stage.WakingCheckStage
            if getattr(cls, _PATCH_MARK, False) and _ORIGINAL_PROCESS is not None:
                cls.process = _ORIGINAL_PROCESS
                setattr(cls, _PATCH_MARK, False)
                logger.info("[免前缀] 唤醒补丁已移除")
        except Exception:
            logger.debug("[免前缀] 移除补丁失败", exc_info=True)

    async def terminate(self):
        self._remove_patch()
