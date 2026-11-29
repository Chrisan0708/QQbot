"""`/help` 帮助菜单插件（自包含版）。

把已加载插件的 `__plugin_meta__` 渲染成一张帮助图，支持插件详情图。

  /help                总览图
  /help -n 插件名       单个插件详情
  /help -id 序号        按帮助图里的序号查详情
  /help -refresh       清空缓存并重建（仅 SUPERUSERS）
"""

import asyncio
from typing import Optional, Sequence

from nonebot import get_driver, get_plugin_config, logger, on_command
from nonebot.adapters import Message
from nonebot.adapters.onebot.v11 import MessageEvent, MessageSegment
from nonebot.exception import FinishedException
from nonebot.matcher import Matcher
from nonebot.params import CommandArg
from nonebot.plugin import PluginMetadata

from .config import Config
from .get_plugin_usage import get_help_usage, get_plugin_detail
from .img_generator import (
    get_detail_img,
    get_img,
    preheat,
    refresh_img,
    shutdown_browser,
)

__plugin_meta__ = PluginMetadata(
    name="帮助菜单",
    description="把所有插件的元信息渲染成帮助图",
    usage=(
        "/help 查看已加载插件列表\n"
        "/help -n 插件名 查看插件详情\n"
        "/help -id 插件ID 查看插件详情\n"
        "/help -refresh 管理员强制刷新帮助图缓存"
    ),
    config=Config,
    supported_adapters={"~onebot.v11"},
    extra={
        "group": "基础命令",
        "badge_color": "green",
    },
)

config = get_plugin_config(Config)
driver = get_driver()

help_cmd = on_command("help", priority=config.priority, block=config.block)


@driver.on_startup
async def _preheat_help_cache() -> None:
    # 后台预热，不阻塞启动
    asyncio.create_task(preheat())


@driver.on_shutdown
async def _close_help_browser() -> None:
    await shutdown_browser()


def _find_option(tokens: Sequence[str], names: Sequence[str]) -> Optional[str]:
    """找形如 `-n 名称` 的选项值。选项不存在返回 None，缺值返回空串。"""
    for idx, token in enumerate(tokens):
        if token in names:
            return tokens[idx + 1] if idx + 1 < len(tokens) else ""
    return None


@help_cmd.handle()
async def _handle_help(event: MessageEvent, args: Message = CommandArg()):
    tokens = args.extract_plain_text().split()

    if any(token in ("-refresh", "--refresh") for token in tokens):
        if event.get_user_id() not in driver.config.superusers:
            await help_cmd.finish("仅管理员可刷新帮助图缓存")
        await _send_overview(help_cmd, force=True)
        return

    plugin_name = _find_option(tokens, ("-n", "-name", "--name"))
    if plugin_name is not None:
        if not plugin_name:
            await help_cmd.finish("用法：/help -n 插件名")
        await _send_detail(help_cmd, plugin_name=plugin_name)
        return

    raw_id = _find_option(tokens, ("-id",))
    if raw_id is not None:
        if not raw_id:
            await help_cmd.finish("用法：/help -id 插件ID")
        try:
            plugin_id = int(raw_id)
        except ValueError:
            await help_cmd.finish(f"无效的插件ID: {raw_id}")
        await _send_detail(help_cmd, plugin_id=plugin_id)
        return

    await _send_overview(help_cmd)


async def _send_detail(
    matcher: type[Matcher],
    plugin_name: Optional[str] = None,
    plugin_id: Optional[int] = None,
) -> None:
    plugin_data = None
    if plugin_name:
        plugin_data = get_plugin_detail(plugin_name=plugin_name)
    elif plugin_id:
        plugin_data = get_plugin_detail(plugin_id=plugin_id)

    if not plugin_data:
        identifier = plugin_name if plugin_name else f"ID:{plugin_id}"
        await matcher.finish(f"未找到插件: {identifier}")
        return

    identifier = plugin_name if plugin_name else f"ID:{plugin_id}"
    logger.info(f"[cmd_list] 正在生成插件详情: {identifier}")

    try:
        img = await get_detail_img(plugin_data)
        if not img:
            await matcher.finish("详情图片生成失败")
        await matcher.finish(MessageSegment.image(img))
    except FinishedException:
        raise
    except Exception as e:
        logger.error(f"[cmd_list] 生成插件详情失败: {e}")
        await matcher.finish("生成插件详情时发生错误")


async def _send_overview(matcher: type[Matcher], force: bool = False) -> None:
    plugins_data = get_help_usage()
    if not plugins_data:
        await matcher.finish("没有插件信息")

    if force:
        logger.info(f"[cmd_list] 管理员强制刷新帮助菜单，共 {len(plugins_data)} 个插件")
    else:
        logger.info(f"[cmd_list] 正在生成帮助菜单，共 {len(plugins_data)} 个插件")

    try:
        if force:
            img = await refresh_img(plugins_data)
            if not img:
                await matcher.finish("帮助图缓存刷新失败，请查看日志")
        else:
            img = await get_img(plugins_data)
            if not img:
                await matcher.finish("图片生成失败")
        await matcher.finish(MessageSegment.image(img))
    except FinishedException:
        raise
    except Exception as e:
        logger.error(f"[cmd_list] 生成帮助菜单失败: {e}")
        await matcher.finish("生成帮助菜单时发生错误")
