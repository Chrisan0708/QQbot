"""帮助图渲染：缓存读取 → 浏览器渲染 → 落盘。

- get_img / get_detail_img：磁盘缓存命中直接返回；未命中时经单飞锁渲染并落盘，
  并发请求在锁上等待、复用同一份渲染结果。
- 浏览器由 BrowserPool 懒启动并常驻，每次渲染只开关 page/context，
  空闲超时后关闭整个浏览器进程。
- 失败语义：渲染失败时若有旧缓存图则降级返回并告警，否则返回 None。
"""

import asyncio
from typing import List, Optional

from nonebot import get_plugin_config, logger

from . import help_cache
from .browser import BrowserPool
from .config import Config
from .models import PluginUsageInfo

plugin_config = get_plugin_config(Config)

_pool = BrowserPool(
    idle_timeout=plugin_config.browser_idle_timeout,
    browser_path=plugin_config.browser_path,
    tag="cmd_list",
)
# 单飞锁：总览/详情/刷新共用一把，渲染本身低频且共用同一个浏览器
_generate_lock = asyncio.Lock()


def _html_builder(plugins_data: List[PluginUsageInfo], title: str, desc: str) -> Optional[str]:
    try:
        from jinja2 import Environment, FileSystemLoader

        env = Environment(loader=FileSystemLoader(str(help_cache.TEMPLATE_DIR)))
        template = env.get_template(help_cache.HELP_TEMPLATE_FILENAME)
        return template.render(plugins=plugins_data, title=title, desc=desc)
    except Exception as e:
        logger.error(f"[cmd_list] 渲染帮助 HTML 失败: {e}")
        return None


def _detail_html_builder(plugin_data: PluginUsageInfo, title: str, desc: str) -> Optional[str]:
    try:
        from jinja2 import Environment, FileSystemLoader

        env = Environment(loader=FileSystemLoader(str(help_cache.TEMPLATE_DIR)))
        template = env.get_template(help_cache.DETAIL_TEMPLATE_FILENAME)
        return template.render(plugin=plugin_data, title=title, desc=desc)
    except Exception as e:
        logger.error(f"[cmd_list] 渲染详情 HTML 失败: {e}")
        return None


async def _render_overview(plugins_data: List[PluginUsageInfo]) -> bytes:
    html_content = _html_builder(
        plugins_data=plugins_data,
        title=plugin_config.bot_name,
        desc="已加载插件列表",
    )
    if not html_content:
        raise RuntimeError("帮助模板渲染失败")
    return await _pool.render(html_content, width=plugin_config.render_width)


async def _render_detail(plugin_data: PluginUsageInfo) -> bytes:
    html_content = _detail_html_builder(
        plugin_data=plugin_data,
        title="插件详情",
        desc=f"{plugin_data.name} 的详细信息",
    )
    if not html_content:
        raise RuntimeError("详情模板渲染失败")
    return await _pool.render(html_content, width=plugin_config.render_width)


async def get_img(plugins_data: List[PluginUsageInfo]) -> Optional[bytes]:
    """总览图：磁盘缓存命中直接返回；未命中时单飞渲染并落盘"""
    expected = help_cache.overview_hash(plugins_data)
    cached = help_cache.get_overview_cache(expected)
    if cached:
        return cached

    async with _generate_lock:
        # 等锁期间可能已被其他请求/预热渲染完成
        cached = help_cache.get_overview_cache(expected)
        if cached:
            return cached

        try:
            png = await _render_overview(plugins_data)
        except Exception as e:
            logger.error(f"[cmd_list] 总览图渲染失败: {e}")
            png = None

        if png:
            help_cache.save_overview_cache(expected, png)
            help_cache.prune_details({p.module_name for p in plugins_data})
            logger.info("[cmd_list] 总览图已重新生成并落盘")
            return png

        # 渲染失败：降级返回旧缓存图（可能是旧内容），完全无缓存则报错
        stale = help_cache.get_overview_stale()
        if stale:
            logger.warning("[cmd_list] 总览图渲染失败，降级返回旧缓存图")
        return stale


async def get_detail_img(plugin_data: PluginUsageInfo) -> Optional[bytes]:
    """详情图：磁盘缓存命中直接返回；未命中时单飞渲染并落盘"""
    module_name = plugin_data.module_name
    expected = help_cache.detail_hash(plugin_data)
    cached = help_cache.get_detail_cache(module_name, expected)
    if cached:
        return cached

    async with _generate_lock:
        cached = help_cache.get_detail_cache(module_name, expected)
        if cached:
            return cached

        try:
            png = await _render_detail(plugin_data)
        except Exception as e:
            logger.error(f"[cmd_list] 插件详情图渲染失败: {module_name}: {e}")
            png = None

        if png:
            help_cache.save_detail_cache(module_name, expected, png)
            logger.info(f"[cmd_list] 插件详情图已生成并落盘: {module_name}")
            return png

        stale = help_cache.get_detail_stale(module_name)
        if stale:
            logger.warning(f"[cmd_list] 插件详情图渲染失败，降级返回旧缓存图: {module_name}")
        return stale


async def refresh_img(plugins_data: List[PluginUsageInfo]) -> Optional[bytes]:
    """手动刷新：清空缓存后强制重建总览图（详情缓存随插件哈希按需重建）"""
    async with _generate_lock:
        help_cache.clear_cache()
        try:
            png = await _render_overview(plugins_data)
        except Exception as e:
            logger.error(f"[cmd_list] 手动刷新总览图失败: {e}")
            return None
        help_cache.save_overview_cache(help_cache.overview_hash(plugins_data), png)
        help_cache.prune_details({p.module_name for p in plugins_data})
        logger.info("[cmd_list] 已手动刷新总览图")
        return png


async def preheat() -> None:
    """启动后台预热：缓存有效则只校验，失效则重建。失败仅记录日志，不影响启动"""
    try:
        from .get_plugin_usage import get_help_usage

        plugins_data = get_help_usage()
        if not plugins_data:
            return

        expected = help_cache.overview_hash(plugins_data)
        if help_cache.get_overview_cache(expected):
            logger.info("[cmd_list] 帮助图缓存有效，跳过预热渲染")
            return

        await get_img(plugins_data)
        logger.info("[cmd_list] 帮助图预热完成")
    except Exception as e:
        logger.warning(f"[cmd_list] 帮助图预热失败（不影响启动）: {e}")


async def shutdown_browser() -> None:
    """进程退出时关闭常驻浏览器"""
    await _pool.close()
