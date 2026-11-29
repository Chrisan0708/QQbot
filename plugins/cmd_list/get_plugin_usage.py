"""从 NoneBot 已加载插件里收集帮助信息。

只认定义了 `__plugin_meta__` 的插件，没有元信息的插件会被跳过。
"""

from typing import List, Optional

from nonebot import get_loaded_plugins, logger

from .models import PluginUsageInfo

help_usages: Optional[List[PluginUsageInfo]] = None


def _stringify(value) -> Optional[str]:
    """允许插件把 Enum 直接塞进 metadata.extra（取 .value）；空值统一成 None。"""
    if value is None:
        return None
    text = getattr(value, "value", value)
    if not isinstance(text, str):
        text = str(text)
    text = text.strip()
    return text or None


def _load_help_usage() -> None:
    global help_usages
    try:
        temp_usages: List[PluginUsageInfo] = []

        for plugin in get_loaded_plugins():
            metadata = plugin.metadata
            if metadata is None:
                continue
            # 库插件（alconna / waiter / uninfo / saa 等）没有用户命令，
            # 且元信息名字经常很怪（saa 的 meta.name 居然是「峯驰物流」），会污染帮助图
            if metadata.type == "library":
                continue

            extra = metadata.extra or {}
            temp_usages.append(
                PluginUsageInfo(
                    name=metadata.name,
                    description=metadata.description or "",
                    usage=metadata.usage or "",
                    group=_stringify(extra.get("group")),
                    module_name=plugin.module_name or "",
                    badge_color=_stringify(extra.get("badge_color")),
                )
            )

        temp_usages.sort(key=lambda item: (item.group or "", item.name))
        for idx, usage in enumerate(temp_usages):
            usage.id = idx + 1
        help_usages = temp_usages
    except Exception as exc:  # 收集失败不应该把 /help 直接打崩
        logger.exception(f"[cmd_list] 收集插件信息失败: {exc}")


def get_help_usage() -> Optional[List[PluginUsageInfo]]:
    if help_usages is None:
        _load_help_usage()
    return help_usages


def get_plugin_detail(
    plugin_name: Optional[str] = None,
    plugin_id: Optional[int] = None,
) -> Optional[PluginUsageInfo]:
    if not plugin_name and not plugin_id:
        return None

    all_usages = get_help_usage()
    if not all_usages:
        return None

    for plugin_info in all_usages:
        if plugin_name and plugin_info.name == plugin_name:
            return plugin_info
        if plugin_id and plugin_info.id == plugin_id:
            return plugin_info
    return None
