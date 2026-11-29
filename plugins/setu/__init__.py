"""setu：来点二次元图。

这个插件是用来替换 `nonebot-plugin-picsetu==0.0.4` 的 —— 原插件「老是发不出来」
不是运气问题，是几个硬伤叠在一起：

1. 它随机挑三家图源，其中 `image.anosu.top` 已经连不上（ConnectError），
   `misaliu.top` 的接口直接 404 —— 80% 的请求注定失败；
2. 下载图片用的是 httpx 默认 5 秒超时，而且 `a_randint == 20 / 70` 两个分支
   什么都不做；pixiv 图床慢的时候必然 Timeout，`except KeyError` 又接不住，
   于是「@bot 色图」直接没反应（日志里只有一条未处理异常）；
3. 发的是图片 URL（`MessageSegment.image(url)`），要 NapCat 自己去下载；
   容器/服务器到 pixiv 图床不通时照样发不出来 —— 和 capoo 的 file:// 是同一类坑。

现在的做法：
- 主图源只用实测可用的 `api.lolicon.app`（支持标签/数量/尺寸/R18 过滤），
  外加 `t.alcy.cc` 兜底；lolicon 的图片地址强制走 `i.pixiv.cat` 镜像
  （同一张冷图 3~5 秒，而默认的 i.pixiv.re 要 9~26 秒）；
- 图在 bot 这边下载成 bytes 再发（适配器会转成 base64://），NapCat 不需要联网；
- 多张图并发下载，每张按「配置尺寸 → 更小尺寸」快速降级，不再一张一张干等；
- 支持本地代理（`SETU_PROXY`），代理连不上会自动退回直连；
- 主图源的图全都没下下来时，自动退回不挑标签的兜底图源并说明；
- 任何一步失败都会回一句提示，不再静默；
- 支持「色图」「涩图」「setu」「来3张猫娘图」几种说法。

注意：`nonebot-plugin-picsetu` 注册了完全相同的「色图 / 涩图 / setu」命令，
两个插件会重复响应（旧插件先回一句「稍等」然后 80% 概率静默失败），所以它已经从
`pyproject.toml` / `requirements.txt` 里移除，不要再装回来。

配置见 `.env.example` 里的 SETU_* 段。
"""

from __future__ import annotations

import asyncio
import re
import time

from nonebot import get_plugin_config, logger, on_command, on_regex
from nonebot.adapters.onebot.v11 import Message, MessageEvent, MessageSegment
from nonebot.matcher import Matcher
from nonebot.params import CommandArg
from nonebot.plugin import PluginMetadata
from nonebot.rule import Rule

from .config import Config
from .sources import (
    Net,
    Picture,
    SetuError,
    alcy_candidates,
    download_picture,
    fetch_at_size,
    lolicon_candidates,
    size_ladder,
)

__plugin_meta__ = PluginMetadata(
    name="来点图",
    description="随机二次元图片（lolicon 主图源 + alcy 兜底，图在本地下载后发送）",
    usage=(
        "色图 / 涩图 / setu —— 随机一张\n"
        "色图 猫娘 —— 按标签来一张\n"
        "色图 猫娘 3 —— 按标签来三张\n"
        "来3张猫娘图 —— 自然语言（群里需要 @机器人）"
    ),
    type="application",
    supported_adapters={"~onebot.v11"},
    config=Config,
)

cfg = get_plugin_config(Config)

_CN_DIGITS = {
    "零": 0,
    "一": 1,
    "二": 2,
    "两": 2,
    "三": 3,
    "四": 4,
    "五": 5,
    "六": 6,
    "七": 7,
    "八": 8,
    "九": 9,
}

# 「来3张猫娘图」「来两张白丝图」——群里默认要求 @机器人
NATURAL_RE = re.compile(
    r"^\s*来\s*(?P<count>\d+|[零一二两三四五六七八九十]+)\s*[张份]\s*(?P<tag>[^\s图]*)\s*图?\s*$"
)

# 冷却记录：session_id -> monotonic 时间
_last_call: dict[str, float] = {}


def parse_count(text: str) -> int | None:
    """把 "3" / "三" / "十二" / "二十" 解析成整数，认不出来返回 None。"""
    text = text.strip()
    if not text:
        return None
    if text.isdigit():
        return int(text)
    if text == "十":
        return 10
    if "十" in text:
        left, _, right = text.partition("十")
        tens = _CN_DIGITS.get(left, 1) if left else 1
        ones = _CN_DIGITS.get(right, 0) if right else 0
        return tens * 10 + ones
    if len(text) == 1 and text in _CN_DIGITS:
        return _CN_DIGITS[text]
    return None


def parse_args(raw: str) -> tuple[int, str]:
    """解析命令参数，返回 (张数, 标签)。

    - `色图`            -> (1, "")
    - `色图 猫娘`       -> (1, "猫娘")
    - `色图 猫娘 3`     -> (3, "猫娘")
    - `色图 3`          -> (3, "")
    """
    count = 0
    tags: list[str] = []
    for token in raw.split():
        value = parse_count(token)
        if value is not None and count == 0:
            count = value
        else:
            tags.append(token)
    return count or 1, " ".join(tags).strip()


def _group_needs_at(event: MessageEvent) -> bool:
    """群里「来N张xxx图」这种自然语言必须 @机器人，免得抢群友的话。"""
    if not cfg.setu_need_at_in_group:
        return True
    if event.message_type == "group":
        return event.is_tome()
    return True


def _cooldown_left(event: MessageEvent) -> float:
    """检查并刷新冷却，返回还要等多少秒（0 表示可以继续）。"""
    if cfg.setu_cooldown <= 0:
        return 0.0
    key = event.get_session_id()
    now = time.monotonic()
    last = _last_call.get(key)
    if last is not None and now - last < cfg.setu_cooldown:
        return cfg.setu_cooldown - (now - last)
    _last_call[key] = now
    if len(_last_call) > 2048:  # 简单清理，防止长期运行无限增长
        for old in [k for k, v in _last_call.items() if now - v > 3600]:
            _last_call.pop(old, None)
    return 0.0


async def _safe_send(matcher: Matcher, message) -> bool:
    """发消息，失败只记日志（比如被禁言、风控、图片太大），不打断整个流程。"""
    try:
        await matcher.send(message)
        return True
    except Exception as e:  # noqa: BLE001
        logger.opt(exception=e).debug(f"[setu] 发送异常：{e!r}")
        logger.warning(f"[setu] 消息发送失败：{type(e).__name__}: {e}")
        return False


async def _resolve(net: Net, pic: Picture, errors: list[str], deadline: float) -> bytes | None:
    """把候选图变成 bytes。

    尺寸按「配置的尺寸 → regular → small」逐级降级：pixiv 图床慢起来
    600KB 的图能磨一分钟，40KB 的小图几秒就下来了，宁可糊一点也别发不出去。
    单次尝试的超时会被总耗时上限卡住，不会出现一张图拖掉整次请求的情况。
    """
    current: Picture | None = pic
    tried: set[str] = set()
    while current is not None and current.size not in tried:
        tried.add(current.size)
        remaining = deadline - time.monotonic()
        if remaining <= 3:
            errors.append("总耗时到上限了，剩下的图跳过")
            return None
        # 留 1.5 秒给「换尺寸 + 发送」，别把总预算全花在一次下载上
        budget = min(cfg.setu_download_timeout, remaining - 1.5)
        started = time.monotonic()
        try:
            data = await asyncio.wait_for(download_picture(net, cfg, current), timeout=budget)
            logger.info(
                f"[setu] {current} ({current.size}) 下载完成 "
                f"{len(data) / 1024:.0f}KB 用时 {time.monotonic() - started:.1f}s"
            )
            return data
        except asyncio.TimeoutError:
            message = f"{current} 下载超时（>{budget:.0f}s）"
        except (SetuError, OSError) as e:
            message = str(e)
        except Exception as e:  # noqa: BLE001  意料之外的错误也要换尺寸，别让整次请求挂掉
            logger.opt(exception=e).warning(f"[setu] {current} 下载异常：{e!r}")
            message = f"{current} 下载异常（{type(e).__name__}）"
        errors.append(message)
        logger.info(f"[setu] {message}，换小尺寸再试")

        smaller = next((s for s in size_ladder(current.size) if s not in tried), None)
        if smaller is None:
            return None
        current = await fetch_at_size(net, cfg, pic, smaller)

    return None


async def _collect(net: Net, count: int, tag: str, errors: list[str]) -> tuple[str, list[Picture]]:
    """依次问主图源 / 兜底图源，返回 (图源名, 候选图)。"""
    for name, provider in (("lolicon", lolicon_candidates), ("alcy", alcy_candidates)):
        try:
            pictures = await provider(net, cfg, count, tag)
        except SetuError as e:
            errors.append(f"{name}: {e}")
            logger.warning(f"[setu] 图源 {name} 失败：{e}")
            continue
        except Exception as e:  # noqa: BLE001
            errors.append(f"{name}: {type(e).__name__}")
            logger.opt(exception=e).warning(f"[setu] 图源 {name} 未预期异常：{e!r}")
            continue
        if pictures:
            return name, pictures
    return "", []


async def _deliver(
    net: Net,
    matcher: Matcher,
    targets: list[Picture],
    errors: list[str],
    deadline: float,
) -> int:
    """并发下载 `targets`，按顺序把图发出去，返回真正发成功的张数。

    连发多张时后面的图在前面发送的同时就已经在下，不用排长队。
    """
    if not targets:
        return 0
    workers = max(1, min(cfg.setu_concurrency, len(targets)))
    semaphore = asyncio.Semaphore(workers)

    async def _download(pic: Picture) -> bytes | None:
        async with semaphore:
            return await _resolve(net, pic, errors, deadline)

    tasks = [asyncio.create_task(_download(pic)) for pic in targets]
    sent = 0
    try:
        for index, (pic, task) in enumerate(zip(targets, tasks)):
            try:
                data = await task
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                logger.opt(exception=e).warning(f"[setu] {pic} 下载阶段未预期异常：{e!r}")
                errors.append(f"{pic}: {type(e).__name__}")
                data = None

            ok = False
            if data is not None:
                ok = await _safe_send(matcher, MessageSegment.image(data))
            # 本地下载失败时，最后再让 NapCat 自己按 URL 拉一次（网络环境可能不一样）
            if not ok and pic.url and pic.data is None:
                logger.info(f"[setu] 本地下载失败，改让 NapCat 直接拉取 {pic.url}")
                ok = await _safe_send(matcher, MessageSegment.image(pic.url))
            if ok:
                sent += 1
            if index < len(targets) - 1:
                # 连发之间稍微停一下，降低被风控的概率
                await asyncio.sleep(0.3)
    finally:
        for task in tasks:
            if not task.done():
                task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
    return sent


async def _serve(matcher: Matcher, event: MessageEvent, count: int, tag: str) -> None:
    count = max(1, min(count, cfg.setu_max_count))
    tag = tag.strip()[:60]

    left = _cooldown_left(event)
    if left > 0:
        await matcher.finish(f"刚发过啦，{left:.0f} 秒后再来~")
        return

    if cfg.setu_announce:
        await _safe_send(matcher, "稍等，图片正在赶来的路上")

    started = time.monotonic()
    deadline = started + cfg.setu_total_timeout
    errors: list[str] = []
    sent = 0
    source = ""

    async with Net(cfg) as net:
        net_mode = net.mode
        source, pictures = await _collect(net, count, tag, errors)
        if pictures:
            sent = await _deliver(net, matcher, pictures[:count], errors, deadline)

        # 主图源的图一张都没下下来（镜像抽风 / 图床 404），退回不挑标签的兜底图源，
        # 总比让用户对着「图没取到」强。
        if sent == 0 and source and source != "alcy":
            try:
                fallback = await alcy_candidates(net, cfg, count, tag)
            except SetuError as e:
                errors.append(f"alcy: {e}")
                logger.warning(f"[setu] 兜底图源也失败：{e}")
            else:
                logger.info(f"[setu] 主图源 {source} 一张都没发出去，改用兜底图源")
                source = "alcy"
                sent = await _deliver(net, matcher, fallback[:count], errors, deadline)

    elapsed = time.monotonic() - started
    if sent:
        logger.info(
            f"[setu] 发送完成 源={source or '?'} 张数={sent}/{count} "
            f"标签={tag!r} 网络={net_mode} 耗时={elapsed:.1f}s 失败={errors[:3]}"
        )
        if source == "alcy" and tag:
            # 兜底图源不支持标签，明确告一声，免得用户以为标签生效了
            await _safe_send(matcher, f"按「{tag}」的图源没取到，这张是随机的~")
        if sent < count:
            await _safe_send(matcher, f"只拿到 {sent} 张，剩下的没拉下来，过会儿再试~")
        return

    logger.warning(
        f"[setu] 取图全部失败 标签={tag!r} 网络={net_mode} "
        f"耗时={elapsed:.1f}s 原因={errors[:5]}"
    )
    await matcher.finish("图没取到（图站或图床抽风了），过一会儿再试试~")


setu_cmd = on_command(
    "setu",
    aliases={"色图", "涩图", "来张色图", "来张涩图"},
    priority=cfg.setu_priority,
    block=True,
)


@setu_cmd.handle()
async def _handle_setu(
    matcher: Matcher, event: MessageEvent, args: Message = CommandArg()
) -> None:
    count, tag = parse_args(args.extract_plain_text())
    await _serve(matcher, event, count, tag)


setu_natural = on_regex(
    NATURAL_RE.pattern,
    priority=cfg.setu_priority,
    block=True,
    rule=Rule(_group_needs_at),
)


@setu_natural.handle()
async def _handle_natural(matcher: Matcher, event: MessageEvent) -> None:
    text = event.get_plaintext()
    matched = NATURAL_RE.match(text)
    if not matched:
        return
    count = parse_count(matched.group("count")) or 1
    await _serve(matcher, event, count, matched.group("tag") or "")
