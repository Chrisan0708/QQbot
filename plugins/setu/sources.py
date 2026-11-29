"""图源与下载。

实测结论（2026-11，本机 + 容器都验证过）：

- `https://api.lolicon.app/setu/v2` 可用，支持标签 / 数量 / 尺寸 / R18 过滤；
  但它只把「请求的那个尺寸」的地址放进 `urls`，换尺寸得按 pid 再查一次
  （见 `fetch_at_size`）。
- `https://t.alcy.cc/pc` 可用，随机 pixiv 图，但不支持标签，只当兜底。
- `image.anosu.top` 已经连不上、`misaliu.top` 直接 404 —— 原 nonebot-plugin-picsetu
  80% 的请求注定失败，本插件不再用它们。
- pixiv 镜像冷图（缓存未命中）实测：i.pixiv.re 9~26 秒、i.pixiv.nl 15~26 秒、
  i.pixiv.cat 3~5 秒（同一张图、字节完全一致）。lolicon 接口的 `proxy` 参数
  可以直接让它返回 i.pixiv.cat 的地址，见 `setu_image_host`。
- 直连只有 50~70KB/s，挂本地代理（127.0.0.1:7897）能到 260KB/s+；
  再叠加「并发下载 + 超时换小尺寸」，才能做到几秒内稳定出图。

本模块只负责「拿到图片候选」和「把候选变成 bytes」，发送逻辑在 __init__.py。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

import httpx
from nonebot import logger

LOLICON_API = "https://api.lolicon.app/setu/v2"
ALCY_API = "https://t.alcy.cc/pc"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36 QQBot-setu/1.0"
)

# 尺寸从大到小排列。降级只往列表右边走：original → regular → small → thumb，
# 绝不能把一张小图「降级」成几 MB 的原图。
SIZE_ORDER = ("original", "regular", "small", "thumb")

# 走代理时可能遇到的「这条路不通」类错误。注意 ConnectError 也可能是目标站自己
# 解析失败，所以 `Net._get` 里会再探一次代理端口，确认代理确实死了才摘掉它。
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


def _image_host(cfg) -> str:
    """`setu_image_host`：图片地址走哪个镜像域名，留空就用 lolicon 的默认值。"""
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
    - 万一代理中途挂了（ProxyError / ConnectError），自动摘掉代理重试，并记住本次请求不再用它，
      避免「代理一关，setu 就整个不可用」。
    """

    def __init__(self, cfg) -> None:
        self.cfg = cfg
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
        self._api = _client(self.cfg.setu_api_timeout, proxy)
        self._dl = _client(self.cfg.setu_download_timeout, proxy)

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


async def lolicon_candidates(net: Net, cfg, count: int, tag: str) -> list[Picture]:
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
    if _image_host(cfg):
        params["proxy"] = _image_host(cfg)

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


async def alcy_candidates(net: Net, cfg, count: int, tag: str) -> list[Picture]:
    """兜底图源：t.alcy.cc 随机 pixiv 图（不支持标签）。"""
    limit = int(cfg.setu_max_image_mb * 1024 * 1024)
    pictures: list[Picture] = []
    for _ in range(count):
        try:
            resp = await net.dl_get(ALCY_API)
            resp.raise_for_status()
        except httpx.HTTPError as e:
            raise SetuError(f"备用图源请求失败（{_http_hint(e)}）") from e
        data = resp.content
        if not data or _image_kind(data) is None:
            raise SetuError("备用图源返回的不是图片")
        if len(data) > limit:
            raise SetuError(f"备用图源返回的图太大（{len(data) / 1048576:.1f}MB）")
        pictures.append(Picture(source="alcy", data=data, tags=[tag] if tag else [], size="regular"))
    if not pictures:
        raise SetuError("备用图源没有返回图片")
    return pictures


async def fetch_at_size(net: Net, cfg, pic: Picture, size: str) -> Picture | None:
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
    if _image_host(cfg):
        params["proxy"] = _image_host(cfg)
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


async def download_picture(net: Net, cfg, pic: Picture) -> bytes:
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
