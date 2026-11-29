from typing import Optional

from pydantic import BaseModel


class Config(BaseModel):
    """帮助菜单插件配置。

    最简单的改法：直接改这里的默认值。
    也可以在 .env 里用 `CMD_LIST__字段名` 覆盖（NoneBot2 插件配置命名规则）。
    """

    # 响应优先级
    priority: int = 10
    # 是否阻塞事件继续向下传递
    block: bool = True
    # 截图视口宽度，建议与模板里的 max-width 匹配
    render_width: int = 900
    # 帮助图标题栏显示的名字
    bot_name: str = "Bot"
    # Chromium 空闲多少秒后自动关闭；<=0 表示常驻不关闭
    browser_idle_timeout: int = 300
    # 自定义 Chromium 可执行文件路径；留空用 playwright 自带的那份
    browser_path: Optional[str] = None
    # 帮助图缓存目录；相对路径按进程工作目录解析
    cache_dir: str = "data/help_cache"
