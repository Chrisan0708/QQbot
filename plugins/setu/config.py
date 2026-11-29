"""setu 插件配置。

所有配置项都可以写在 `.env` 里（大小写不敏感），字段名 `setu_xxx` 对应
环境变量 `SETU_XXX`，例如：

    SETU_PROXY=http://127.0.0.1:7897
    SETU_SIZE=regular
    SETU_MAX_COUNT=5

不写就用下面的默认值。
"""

from pydantic import BaseModel, Field


class Config(BaseModel):
    """取图插件的配置（全部有默认值，不配也能用）。"""

    # 响应优先级：别比自动回复类插件低，否则命令会被别的插件先吃掉
    setu_priority: int = Field(default=5, ge=0, le=100, description="匹配优先级")

    # 请求代理。留空 = 直连；填 http://127.0.0.1:7897 这类地址就走代理。
    # 实测 pixiv 图床直连只有 50~70KB/s，走本地代理能到 260KB/s+，
    # 一张 regular 从 10 秒降到 2 秒 —— 这是「发不出来」和「秒发」的分水岭。
    # 代理连不上会自动退回直连，不会因此整个功能不可用。
    setu_proxy: str = Field(default="", description="请求 API / 图片时使用的 HTTP 代理，留空直连")

    # 图片镜像域名。lolicon 默认返回 i.pixiv.re 的地址，而它的「冷图」
    # （缓存未命中，随机图基本都是）实测要 9~26 秒；同一张图换 i.pixiv.cat
    # 只要 3~5 秒，字节完全一致。留空就用 lolicon 默认（i.pixiv.re）。
    # 可选：i.pixiv.cat / i.pixiv.re / i.pixiv.nl
    setu_image_host: str = Field(default="i.pixiv.cat", description="图片镜像域名，留空用 lolicon 默认")

    # 调 API 的超时（秒）：只是拿一份 JSON，给 10 秒足够了
    setu_api_timeout: float = Field(default=10.0, gt=0, le=120, description="调用图站 API 的超时（秒）")
    # 下载图片的超时（秒）：这是「每个尺寸一次尝试」的上限，不是整次请求的。
    # pixiv 图床慢起来 600KB 能磨一分钟，10 秒没下来就直接换小尺寸，比干等强。
    setu_download_timeout: float = Field(
        default=10.0, gt=0, le=300, description="单个尺寸下载尝试的超时（秒）"
    )
    # 同一个尺寸下载失败时的重试次数（不含第一次）。网络抖动重试一次就够，
    # 再多只会把总耗时拖长；真正的容错靠「换小尺寸」。
    setu_retries: int = Field(default=1, ge=0, le=5, description="下载失败重试次数")
    # 一次取图的整体时间上限（秒）：到点就不再等剩下的图，直接回结果
    setu_total_timeout: float = Field(default=45.0, gt=0, le=180, description="一次取图的总耗时上限（秒）")
    # 同时下载几张图。并发能显著缩短多张图的等待时间，但也别把带宽全占满。
    setu_concurrency: int = Field(default=3, ge=1, le=10, description="同时下载的图片数上限")

    # 一次最多要几张（QQ 连发太多容易被风控）
    setu_max_count: int = Field(default=5, ge=1, le=10, description="单次请求的图片数上限")
    # 取 18+ 图？默认关闭，开了要有心理准备
    setu_r18: bool = Field(default=False, description="是否允许 R18 图")
    # 图片尺寸：original / regular / small / thumb
    # regular 是 1200px 左右的版本，约 200~600KB，清晰度和发送成功率最平衡；
    # original 常有 2~8MB，base64 之后消息会很大，反而容易发不出去。
    setu_size: str = Field(default="regular", description="图片尺寸：original/regular/small/thumb")
    # 排除 AI 生成的图
    setu_exclude_ai: bool = Field(default=False, description="是否排除 AI 生成的作品")

    # 单张图大小上限（MB）：超过就换更小的尺寸，避免 base64 太大把消息撑爆
    setu_max_image_mb: float = Field(default=5.0, gt=0, le=30, description="单张图片大小上限（MB）")

    # 拿到命令后先回一句「稍等，图片正在赶来的路上」
    setu_announce: bool = Field(default=True, description="是否先回一句等待提示")

    # 群聊里「来N张xxx图」这种自然语言触发，是否必须 @机器人（命令 /色图 不受影响）
    setu_need_at_in_group: bool = Field(default=True, description="群聊自然语言触发是否需要 @机器人")

    # 同一个人连续要图的冷却时间（秒），0 = 不限制
    setu_cooldown: float = Field(default=5.0, ge=0, le=300, description="同一用户两次取图的冷却时间（秒）")
