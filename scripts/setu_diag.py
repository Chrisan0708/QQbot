"""setu（涩图插件）取图链路体检：DNS → TCP → 图源 API → 图片下载 → 代理。

用法（服务器上，不需要重建镜像）：
    cd ~/qqbot
    docker compose exec -T qqbot python - < scripts/setu_diag.py

用法（Windows 本地）：
    .venv\\Scripts\\python.exe scripts\\setu_diag.py

看什么：
- DNS 一行是 FAIL            -> 容器 DNS 坏了（检查 /etc/resolv.conf、docker 的 dns 配置）
- TCP 一行超时/拒绝          -> 出网被挡（安全组 / 防火墙 / 运营商）
- API 返回 403 / 503         -> 图站把服务器 IP 挡了（换图源或挂代理）
- API 正常但图片下载超时      -> 图床慢，调大 SETU_DOWNLOAD_TIMEOUT 或换 SETU_IMAGE_HOST
- 代理一行 FAIL              -> SETU_PROXY 不可用（容器里不能写 127.0.0.1）
"""

import asyncio
import os
import socket
import time

import httpx

HOSTS = {
    "api.lolicon.app": "https://api.lolicon.app/setu/v2?num=1&size=small",
    "t.alcy.cc": "https://t.alcy.cc/pc",
    "www.loliapi.com": "https://www.loliapi.com/acg/",
}

IMG_HOST = "i.pixiv.cat"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124.0 Safari/537.36"


def line(*parts) -> None:
    print(" | ".join(str(p) for p in parts))


def dump_env() -> None:
    print("== 环境变量（容器里就是 .env 传进来的）")
    for key in sorted(k for k in os.environ if k.upper().startswith("SETU")):
        line(f"  {key}={os.environ[key]}")
    if not any(k.upper().startswith("SETU") for k in os.environ):
        print("  （没有 SETU_* 变量，用默认值）")


def resolve(host: str) -> list[str]:
    t0 = time.perf_counter()
    try:
        infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except Exception as e:
        line(f"  {host:18s} DNS FAIL  {type(e).__name__}: {e}  {time.perf_counter() - t0:.1f}s")
        return []
    ips = []
    for *_, addr in infos:
        if addr[0] not in ips:
            ips.append(addr[0])
    line(f"  {host:18s} -> {', '.join(ips[:4])}  {time.perf_counter() - t0:.1f}s")
    return ips


def tcp_probe(host: str, port: int) -> None:
    t0 = time.perf_counter()
    try:
        with socket.create_connection((host, port), timeout=5):
            pass
        line(f"  {host}:{port} TCP OK  {time.perf_counter() - t0:.1f}s")
    except Exception as e:
        line(f"  {host}:{port} TCP FAIL  {type(e).__name__}  {time.perf_counter() - t0:.1f}s")


async def http_probe(name: str, url: str, proxy: str | None = None, timeout: float = 12.0) -> None:
    t0 = time.perf_counter()
    try:
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(timeout, connect=8),
            follow_redirects=True,
            headers={"User-Agent": UA},
            proxy=proxy,
            trust_env=not proxy,
        ) as client:
            resp = await client.get(url)
        dt = time.perf_counter() - t0
        body = resp.content[:4]
        kind = "image" if body[:3] == b"\xff\xd8\xff" or body[:4] == b"\x89PNG" or body[:6] == b"GIF89a" or body[:4] == b"RIFF" else "?"
        line(
            f"  {name:22s} HTTP {resp.status_code} {len(resp.content) / 1024:7.1f}KB "
            f"{dt:5.1f}s type={resp.headers.get('content-type', '?')[:24]} data={kind}"
        )
        if resp.status_code == 200 and name.startswith("lolicon") and kind != "image":
            print("    body:", resp.text[:200].replace("\n", " "))
    except Exception as e:
        line(f"  {name:22s} FAIL {type(e).__name__}: {str(e)[:80]}  {time.perf_counter() - t0:.1f}s")


async def main() -> None:
    dump_env()

    print("\n== DNS")
    ips = {host: resolve(host) for host in list(HOSTS) + [IMG_HOST]}

    print("\n== TCP 443")
    for host in list(HOSTS) + [IMG_HOST]:
        if ips[host]:
            tcp_probe(ips[host][0], 443)

    print("\n== 图源请求（直连，12s 超时）")
    for name, url in HOSTS.items():
        await http_probe(name, url)

    print("\n== 图片下载（直连 i.pixiv.cat，随便找一张）")
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=True, headers={"User-Agent": UA}) as client:
            resp = await client.get(
                "https://api.lolicon.app/setu/v2",
                params={"num": 1, "size": "small", "proxy": IMG_HOST},
            )
            urls = (resp.json().get("data") or [{}])[0].get("urls") or {}
        if urls:
            for size, url in urls.items():
                await http_probe(f"download {size}", url)
        else:
            print("  拿不到图片地址（lolicon 没返回），上面的 API 检查已经能说明问题")
    except Exception as e:
        print(f"  FAIL {type(e).__name__}: {e}")

    proxy = (os.environ.get("SETU_PROXY") or "").strip()
    print(f"\n== 代理 {proxy or '（未配置）'}")
    if proxy:
        try:
            url = httpx.URL(proxy)
            tcp_probe(url.host, url.port or 80)
        except Exception as e:
            print(f"  代理地址解析失败：{e}")
        await http_probe("proxy -> lolicon", HOSTS["api.lolicon.app"], proxy=proxy)
        await http_probe("proxy -> alcy", HOSTS["t.alcy.cc"], proxy=proxy)
    else:
        print("  没有配置 SETU_PROXY，全部走直连")

    print("\n== 结论提示")
    print("  DNS 全 FAIL         -> 容器 DNS 问题")
    print("  TCP 全超时          -> 服务器出网被挡")
    print("  API 403/503         -> 图站封了服务器 IP，换图源/挂代理")
    print("  图片下载超时        -> 图床慢，调大 SETU_DOWNLOAD_TIMEOUT")
    print("  代理 TCP FAIL       -> SETU_PROXY 不可用（容器里别写 127.0.0.1）")


asyncio.run(main())
