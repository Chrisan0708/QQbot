from dataclasses import dataclass
from typing import Optional


@dataclass(eq=False)
class PluginUsageInfo:
    """帮助图渲染用的单个插件信息（就是模板里的 plugin 对象）。"""

    # 插件名称（metadata.name）
    name: str
    # 插件功能介绍（metadata.description）
    description: str = ""
    # 插件使用方法（metadata.usage）
    usage: str = ""
    # 插件组别，模板按它分区；None 归入"未分组"
    group: Optional[str] = None
    # 模块名（plugin.module_name）
    module_name: str = ""
    # 卡片右上角状态点颜色：green / blue / yellow；None 表示不画
    badge_color: Optional[str] = None
    # 帮助图里的序号，按排序结果自动填充
    id: Optional[int] = None
