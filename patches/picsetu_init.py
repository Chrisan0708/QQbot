"""picsetu 补丁：让「涩图插件」真的能把图发出来。

原始 nonebot-plugin-picsetu==0.0.4 的问题（Dockerfile 会把本文件覆盖到
`.venv/Lib/site-packages/nonebot_plugin_picsetu/__init__.py`）：

1. 随机挑三家图源，其中 `image.anosu.top` 已连不上（ConnectError）、
   `misaliu.top` 直接 404 —— 80% 的请求注定失败；
2. 下载图片用 httpx 默认 5 秒超时，pixiv 图床慢时必然 Timeout，`except KeyError`
   又接不住，于是「@bot 色图」直接没反应（日志里只有一条未处理异常）；
3. 发的是图片 URL（`MessageSegment.image(url)`），要 NapCat 自己去下载；
   容器/服务器到 pixiv 图床不通时照样发不出来。

补丁后的行为（插件名、命令、配置前缀都保持「涩图插件」原样）：
- 主图源只用实测可用的 `api.lolicon.app`（支持标签/数量/尺寸/R18 过滤），
  `t.alcy.cc` 兜底；图片地址强制走 `i.pixiv.cat` 镜像
  （同一张冷图 9~26 秒 → 3~5 秒）；
- 图在 bot 这边下载成 bytes 再发（适配器转 base64），NapCat 不需要联网；
- 多张图并发下载，单次下载超时立即降级 regular → small → thumb；
- 支持 `SETU_PROXY`，代理探测不通自动直连；
- 主图源的图一张都下不来时，自动退回不挑标签的兜底图源并说明；
- 任何一步失败都会回一句提示，不再静默。

本地（非 Docker）也要手动打一次补丁，否则跑的还是上游原版：
    Copy-Item patches\\picsetu_init.py .venv\\Lib\\site-packages\\nonebot_plugin_picsetu\\__init__.py -Force
"""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field

import httpx
from nonebot import get_plugin_config, logger, on_command
from nonebot.adapters.onebot.v11 import Message, MessageEvent, MessageSegment
from nonebot.matcher import Matcher
from nonebot.params import CommandArg
from nonebot.plugin import PluginMetadata
from pydantic import BaseModel, Field

__plugin_meta__ = PluginMetadata(
    name="涩图插件",
    description="随机二次元图片（lolicon 主图源 + alcy 兜底，图在本地下载后发送）",
    usage=(
        "setu / 色图 / 涩图 —— 随机一张\n"
        "色图 猫娘 —— 按标签来一张\n"
        "色图 猫娘 3 —— 按标签来三张"
    ),
    type="application",
    homepage="https://github.com/zhongwen-4/nonebot-plugin-picsetu",
    supported_adapters={"~onebot.v11"},
)


class Config(BaseModel):
    """取图配置（全部有默认值，写在 .env 里，字段名 setu_xxx 对应 SETU_XXX）。"""

    # 响应优先级：别比自动回复类插件低，否则命令会被别的插件先吃掉
    setu_priority: int = Field(default=5, ge=0, le=100, description="匹配优先级")

    # 请求代理。留空 = 直连；填 http://127.0.0.1:7897 这类地址就走代理。
    # 实测 pixiv 图床直连只有 50~70KB/s，走本地代理能到 260KB/s+。
    # 代理连不上会自动退回直连，不会因此整个功能不可用。
    setu_proxy: str = Field(default="", description="请求 API / 图片时使用的 HTTP 代理，留空直连")

    # 图片镜像域名。lolicon 默认返回 i.pixiv.re，冷图（随机图基本都是）要 9~26 秒；
    # 同一张图换 i.pixiv.cat 只要 3~5 秒，字节完全一致。留空用 lolicon 默认。
    setu_image_host: str = Field(default="i.pixiv.cat", description="图片镜像域名，留空用 lolicon 默认")

    setu_api_timeout: float = Field(default=10.0, gt=0, le=120, description="调用图站 API 的超时（秒）")
    setu_download_timeout: float = Field(
        default=10.0, gt=0, le=300, description="单个尺寸下载尝试的超时（秒）"
    )
    setu_retries: int = Field(default=1, ge=0, le=5, description="下载失败重试次数")
    setu_total_timeout: float = Field(default=45.0, gt=0, le=180, description="一次取图的总耗时上限（秒）")
    setu_concurrency: int = Field(default=3, ge=1, le=10, description="同时下载的图片数上限")

    setu_max_count: int = Field(default=5, ge=1, le=10, description="单次请求的图片数上限")
    setu_r18: bool = Field(default=False, description="是否允许 R18 图")
    setu_size: str = Field(default="regular", description="图片尺寸：original/regular/small/thumb")
    setu_exclude_ai: bool = Field(default=False, description="是否排除 AI 生成的作品")
    setu_max_image_mb: float = Field(default=5.0, gt=0, le=30, description="单张图片大小上限（MB）")
    setu_announce: bool = Field(default=True, description="是否先回一句等待提示")
    # 失败时把原因（ConnectTimeout / HTTP 403 / 图源没图…）一并回出去，方便排查服务器网络
    setu_show_error_reason: bool = Field(default=True, description="取图失败时回复里是否带上原因")
    setu_cooldown: float = Field(default=5.0, ge=0, le=300, description="同一用户两次取图的冷却时间（秒）")


cfg = get_plugin_config(Config)

LOLICON_API = "https://api.lolicon.app/setu/v2"
ALCY_API = "https://t.alcy.cc/pc"
# 国内直连也能用的随机图源（托管在国内 IP 段），留给国内云服务器当最后兜底
LOLIAPI = "https://www.loliapi.com/acg/"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 QQBot-setu/1.0"
)

# 尺寸从大到小排列。降级只往列表右边走：original → regular → small → thumb，
# 绝不能把一张小图「降级」成几 MB 的原图。
SIZE_ORDER = ("original", "regular", "small", "thumb")

# 走代理时可能遇到的「这条路不通」类错误。ConnectError 也可能是目标站自己
# 解析失败，所以 Net._get 里会再探一次代理端口，确认代理确实死了才摘掉它。
_PROXY_ERRORS = (httpx.ProxyError, httpx.ConnectError, httpx.ConnectTimeout)


class SetuError(RuntimeError):
    """取图链路里可以预期的失败（网络、接口挂了、没有图），消息直接给用户看。"""


class TooLargeError(SetuError):
    """图太大了，需要换小尺寸。"""


class ImageUnavailable(SetuError):
    """这张图的地址失效了（比如 pixiv 原图被删，404），换尺寸或换一张。"""


@dataclass
class Picture:
    """一张待发送的图。data 有值就直接发，否则按 url 下载。"""

    source: str
    url: str | None = None
    data: bytes | None = None
    pid: int | None = None
    page: int = 0
    title: str = ""
    author: str = ""
    tags: list[str] = field(default_factory=list)
    size: str = "regular"

    def __str__(self) -> str:
        if self.pid is not None:
            return f"{self.source}#{self.pid}"
        return self.source


def _check_size(value: str) -> str:
    size = (value or "").strip().lower()
    return size if size in SIZE_ORDER else "regular"


def size_ladder(size: str) -> tuple[str, ...]:
    """`size` 之后还可以降级到的更小尺寸（按从大到小）。"""
    return SIZE_ORDER[SIZE_ORDER.index(_check_size(size)) + 1 :]


def _image_host() -> str:
    return (getattr(cfg, "setu_image_host", "") or "").strip()


def _client(timeout: float, proxy: str | None) -> httpx.AsyncClient:
    kwargs: dict = {
        "timeout": httpx.Timeout(timeout, connect=min(10.0, timeout)),
        "follow_redirects": True,
        "headers": {"User-Agent": USER_AGENT},
        # 显式配了代理就别再被系统里的 HTTP_PROXY / HTTPS_PROXY 二次覆盖
        "trust_env": not proxy,
    }
    if proxy:
        kwargs["proxy"] = proxy
    try:
        return httpx.AsyncClient(**kwargs)
    except Exception as e:  # 比如 socks5 代理没装 httpx[socks]
        logger.warning(f"[setu] 初始化代理客户端失败（{type(e).__name__}: {e}），改用直连")
        kwargs.pop("proxy", None)
        kwargs["trust_env"] = True
        return httpx.AsyncClient(**kwargs)


def _proxy_address(proxy: str) -> tuple[str, int] | None:
    try:
        url = httpx.URL(proxy)
    except Exception:
        return None
    if not url.host:
        return None
    return url.host, url.port or (443 if url.scheme == "https" else 80)


async def _proxy_alive(proxy: str) -> bool:
    """1.5 秒内能连上代理端口就算活着；连不上就别让后面每个请求都卡一次超时。"""
    address = _proxy_address(proxy)
    if address is None:
        return True  # 地址都解析不了，交给 httpx 报错，别在这里假装它死了
    try:
        _, writer = await asyncio.wait_for(asyncio.open_connection(*address), timeout=1.5)
    except Exception:
        return False
    writer.close()
    try:
        await writer.wait_closed()
    except Exception:
        pass
    return True


class Net:
    """一次取图请求里共用的 httpx 客户端。

    - 配了 `setu_proxy` 就先走代理，进入时探测端口，探测不通直接直连；
    - 万一代理中途挂了，自动摘掉代理重试，并记住本次请求不再用它。
    """

    def __init__(self) -> None:
        self.proxy = (getattr(cfg, "setu_proxy", "") or "").strip()
        self._direct = not self.proxy
        self._api: httpx.AsyncClient | None = None
        self._dl: httpx.AsyncClient | None = None

    async def __aenter__(self) -> "Net":
        if self.proxy and not await _proxy_alive(self.proxy):
            logger.warning(f"[setu] 代理 {self.proxy} 连不上，本次改用直连")
            self._direct = True
        self._build()
        return self

    async def __aexit__(self, *_exc) -> None:
        await self._close()

    @property
    def mode(self) -> str:
        return "direct" if self._direct else "proxy"

    def _build(self) -> None:
        proxy = None if self._direct else self.proxy
        self._api = _client(cfg.setu_api_timeout, proxy)
        self._dl = _client(cfg.setu_download_timeout, proxy)

    async def _close(self) -> None:
        clients = (self._api, self._dl)
        self._api = self._dl = None
        for client in clients:
            if client is not None:
                try:
                    await client.aclose()
                except Exception:
                    pass

    async def api_get(self, url: str, **kwargs) -> httpx.Response:
        return await self._get("api", url, **kwargs)

    async def dl_get(self, url: str, **kwargs) -> httpx.Response:
        return await self._get("dl", url, **kwargs)

    async def _get(self, kind: str, url: str, **kwargs) -> httpx.Response:
        client = self._api if kind == "api" else self._dl
        if client is None:
            raise SetuError("网络客户端没有初始化")
        try:
            return await client.get(url, **kwargs)
        except _PROXY_ERRORS as e:
            if self._direct:
                raise
            if isinstance(e, (httpx.ConnectError, httpx.ConnectTimeout)) and await _proxy_alive(
                self.proxy
            ):
                # 代理端口还活着，那大概率是目标站自己连不上（DNS/超时），
                # 别误伤代理、把后面本来能走的请求全变成直连
                raise
            logger.warning(f"[setu] 代理 {self.proxy} 请求失败（{type(e).__name__}），本次改用直连")
            self._direct = True
            await self._close()
            self._build()
            client = self._api if kind == "api" else self._dl
            if client is None:
                raise
            return await client.get(url, **kwargs)


def _http_hint(error: httpx.HTTPError) -> str:
    """把 httpx 异常翻成一句人话（带状态码，排查时最有用）。"""
    if isinstance(error, httpx.HTTPStatusError):
        return f"HTTP {error.response.status_code}"
    return type(error).__name__


def _image_kind(data: bytes) -> str | None:
    """认一下图片魔数：图床偶尔会回一段 HTML 错误页，别当图片发出去。"""
    if data[:3] == b"\xff\xd8\xff":
        return "jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "png"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "gif"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data[:2] == b"BM":
        return "bmp"
    return None


async def _get_json(net: Net, url: str, **kwargs) -> dict:
    try:
        resp = await net.api_get(url, **kwargs)
        resp.raise_for_status()
    except httpx.HTTPError as e:
        raise SetuError(f"接口请求失败（{_http_hint(e)}）") from e
    try:
        payload = resp.json()
    except ValueError as e:
        raise SetuError("接口返回的不是 JSON") from e
    if not isinstance(payload, dict):
        raise SetuError("接口返回结构不对")
    return payload


async def lolicon_candidates(net: Net, count: int, tag: str) -> list[Picture]:
    """主图源：lolicon，支持标签。"""
    size = _check_size(cfg.setu_size)
    params: dict = {
        "num": count,
        "r18": 1 if cfg.setu_r18 else 0,
        "size": size,
    }
    if tag:
        params["tag"] = tag
    if cfg.setu_exclude_ai:
        params["excludeAI"] = "true"
    # 让 lolicon 直接把地址指向更快的镜像（冷图 3~5 秒 vs 默认 i.pixiv.re 的 9~26 秒）
    if _image_host():
        params["proxy"] = _image_host()

    try:
        payload = await _get_json(net, LOLICON_API, params=params)
    except SetuError as e:
        raise SetuError(f"lolicon {e}") from e

    if payload.get("error"):
        raise SetuError(f"lolicon 报错：{payload['error']}")

    pictures: list[Picture] = []
    for item in payload.get("data") or []:
        urls = item.get("urls") or {}
        url = urls.get(size) or next((u for u in urls.values() if u), None)
        if not url:
            continue
        pictures.append(
            Picture(
                source="lolicon",
                url=url,
                pid=item.get("pid"),
                page=item.get("p") or 0,
                title=item.get("title") or "",
                author=item.get("author") or "",
                tags=item.get("tags") or [],
                size=size,
            )
        )

    if not pictures:
        hint = f"标签「{tag}」可能太冷门" if tag else "图站暂时没返回图片"
        raise SetuError(f"没取到图：{hint}")
    return pictures


async def _random_candidates(net: Net, count: int, tag: str, api: str, name: str) -> list[Picture]:
    """通用兜底图源：GET 一个固定地址，直接拿图片字节（不支持标签）。"""
    limit = int(cfg.setu_max_image_mb * 1024 * 1024)
    pictures: list[Picture] = []
    for _ in range(count):
        try:
            resp = await net.dl_get(api)
            resp.raise_for_status()
        except httpx.HTTPError as e:
            raise SetuError(f"{name} 请求失败（{_http_hint(e)}）") from e
        data = resp.content
        if not data or _image_kind(data) is None:
            raise SetuError(f"{name} 返回的不是图片")
        if len(data) > limit:
            raise SetuError(f"{name} 返回的图太大（{len(data) / 1048576:.1f}MB）")
        pictures.append(Picture(source=name, data=data, tags=[tag] if tag else [], size="regular"))
    if not pictures:
        raise SetuError(f"{name} 没有返回图片")
    return pictures


async def alcy_candidates(net: Net, count: int, tag: str) -> list[Picture]:
    """兜底图源：t.alcy.cc 随机 pixiv 图（不支持标签）。"""
    return await _random_candidates(net, count, tag, ALCY_API, "alcy")


async def loliapi_candidates(net: Net, count: int, tag: str) -> list[Picture]:
    """兜底图源 2：loliapi 随机二次元图（国内直连友好，不支持标签）。"""
    return await _random_candidates(net, count, tag, LOLIAPI, "loliapi")


async def fetch_at_size(net: Net, pic: Picture, size: str) -> Picture | None:
    """按 pid 换一个尺寸重新要（lolicon 支持），用于图片太大 / 原图 404 / 下载太慢时降级。"""
    if pic.source != "lolicon" or pic.pid is None:
        return None
    size = _check_size(size)
    params = {
        "pid": pic.pid,
        "p": pic.page,
        "r18": 1 if cfg.setu_r18 else 0,
        "size": size,
    }
    if _image_host():
        params["proxy"] = _image_host()
    try:
        payload = await _get_json(net, LOLICON_API, params=params)
    except SetuError as e:
        logger.warning(f"[setu] 换尺寸失败 pid={pic.pid} size={size}: lolicon {e}")
        return None

    for item in payload.get("data") or []:
        url = (item.get("urls") or {}).get(size)
        if url:
            return Picture(
                source="lolicon",
                url=url,
                pid=item.get("pid", pic.pid),
                page=item.get("p", pic.page),
                title=pic.title,
                author=pic.author,
                tags=pic.tags,
                size=size,
            )
    return None


async def download_picture(net: Net, pic: Picture) -> bytes:
    """把候选图下载成 bytes。

    - 超过大小上限：TooLargeError（调用方换尺寸继续）
    - 4xx（图被删了 / 地址失效）：ImageUnavailable（换尺寸继续，别傻等重试）
    - 网络抖动 / 超时 / 5xx：重试 `setu_retries` 次后抛 SetuError
    - 下回来的不是图片（HTML 错误页）：SetuError（重试一次，还不行就换尺寸）
    """
    limit = int(cfg.setu_max_image_mb * 1024 * 1024)

    if pic.data is not None:
        if _image_kind(pic.data) is None:
            raise SetuError(f"{str(pic)} 返回的不是图片")
        if len(pic.data) > limit:
            raise TooLargeError(f"{str(pic)} 图片太大（{len(pic.data) / 1048576:.1f}MB）")
        return pic.data

    if not pic.url:
        raise SetuError(f"{str(pic)} 没有图片地址")

    last_error: Exception | None = None

    for attempt in range(cfg.setu_retries + 1):
        if attempt:
            await asyncio.sleep(0.5)
        try:
            resp = await net.dl_get(pic.url)
            resp.raise_for_status()
            data = resp.content
            if not data:
                raise SetuError("下载到 0 字节")
            if len(data) > limit:
                raise TooLargeError(f"{str(pic)} 图片太大（{len(data) / 1048576:.1f}MB）")
            if _image_kind(data) is None:
                content_type = resp.headers.get("content-type", "?")
                raise SetuError(f"{str(pic)} 下载到的不是图片（{content_type}）")
            return data
        except (TooLargeError, ImageUnavailable):
            raise
        except httpx.HTTPStatusError as e:
            code = e.response.status_code
            if 400 <= code < 500 and code not in (408, 429):
                # 4xx 基本是这张图本身就没了（pixiv 原图 404 很常见），重试没意义
                raise ImageUnavailable(f"{str(pic)} 图片地址失效（HTTP {code}）") from e
            last_error = e
            logger.debug(f"[setu] 下载失败 {pic} 第 {attempt + 1} 次：HTTP {code}")
        except (httpx.HTTPError, SetuError) as e:
            last_error = e
            hint = _http_hint(e) if isinstance(e, httpx.HTTPError) else str(e)
            logger.debug(f"[setu] 下载失败 {pic} 第 {attempt + 1} 次：{hint}")

    if last_error is None:
        hint = "未知错误"
    elif isinstance(last_error, httpx.HTTPError):
        hint = _http_hint(last_error)
    else:
        hint = str(last_error)
    raise SetuError(f"{str(pic)} 下载失败（{hint}）")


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


# 冷却记录：session_id -> monotonic 时间
_last_call: dict[str, float] = {}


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
            data = await asyncio.wait_for(download_picture(net, current), timeout=budget)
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
        current = await fetch_at_size(net, pic, smaller)

    return None


async def _collect(net: Net, count: int, tag: str, errors: list[str]) -> tuple[str, list[Picture]]:
    """依次问主图源 / 兜底图源，返回 (图源名, 候选图)。

    顺序按「质量 → 可用性」排：lolicon（支持标签）→ alcy → loliapi。
    """
    providers = (
        ("lolicon", lolicon_candidates),
        ("alcy", alcy_candidates),
        ("loliapi", loliapi_candidates),
    )
    for name, provider in providers:
        try:
            pictures = await provider(net, count, tag)
        except SetuError as e:
            errors.append(str(e))
            logger.warning(f"[setu] 图源 {name} 失败：{e}")
            continue
        except Exception as e:  # noqa: BLE001
            errors.append(f"{name} 异常（{type(e).__name__}）")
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

    async with Net() as net:
        net_mode = net.mode
        source, pictures = await _collect(net, count, tag, errors)
        if pictures:
            sent = await _deliver(net, matcher, pictures[:count], errors, deadline)

        # lolicon 的图一张都没下下来（镜像抽风 / 图床 404），改用不挑标签的兜底图源，
        # 总比让用户对着「图没取到」强。
        if sent == 0 and source == "lolicon":
            for name, provider in (("alcy", alcy_candidates), ("loliapi", loliapi_candidates)):
                try:
                    fallback = await provider(net, count, tag)
                except SetuError as e:
                    errors.append(str(e))
                    logger.warning(f"[setu] 兜底图源 {name} 也失败：{e}")
                    continue
                logger.info(f"[setu] 主图源 lolicon 没出图，改用兜底图源 {name}")
                source = name
                sent = await _deliver(net, matcher, fallback[:count], errors, deadline)
                if sent:
                    break

    elapsed = time.monotonic() - started
    if sent:
        logger.info(
            f"[setu] 发送完成 源={source or '?'} 张数={sent}/{count} "
            f"标签={tag!r} 网络={net_mode} 耗时={elapsed:.1f}s 失败={errors[:3]}"
        )
        if source != "lolicon" and tag:
            # 兜底图源不支持标签，明确告一声，免得用户以为标签生效了
            await _safe_send(matcher, f"按「{tag}」的图源没取到，这张是随机的~")
        if sent < count:
            await _safe_send(matcher, f"只拿到 {sent} 张，剩下的没拉下来，过会儿再试~")
        return

    logger.warning(
        f"[setu] 取图全部失败 标签={tag!r} 网络={net_mode} "
        f"耗时={elapsed:.1f}s 原因={errors[:5]}"
    )
    # 把失败原因回给用户：管理员自己用，能直接看出是网络（ConnectTimeout/ConnectError）、
    # 图源没图，还是图床 404，不用再去翻容器日志。
    hint = "；".join(errors[:3]) if errors else "未知原因"
    if len(hint) > 120:
        hint = hint[:120] + "…"
    if cfg.setu_show_error_reason:
        await matcher.finish(f"图没取到（{hint}），过一会儿再试试~")
    else:
        await matcher.finish("图没取到（图站或图床抽风了），过一会儿再试试~")


setu_cmd = on_command(
    "setu",
    aliases={"色图", "涩图"},
    priority=cfg.setu_priority,
    block=True,
)


@setu_cmd.handle()
async def _handle_setu(
    matcher: Matcher, event: MessageEvent, args: Message = CommandArg()
) -> None:
    count, tag = parse_args(args.extract_plain_text())
    await _serve(matcher, event, count, tag)
