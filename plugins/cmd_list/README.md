# cmd_list — `/help` 帮助菜单插件（自包含版）

从谛听 bot 的 `src/plugins/cmd_list` 拆出来的独立插件：把 NoneBot 已加载插件的
`__plugin_meta__` 渲染成一张帮助图，支持按名称/序号查单个插件详情。

> 适用：**NoneBot2 + OneBot v11**（QQ）。渲染依赖 Playwright(Chromium) + Jinja2。

## 目录结构

```
cmd_list/
├── __init__.py          # /help 指令、参数解析、启动预热和退出钩子
├── config.py            # 配置（优先级、标题名、视口宽度、缓存目录…）
├── models.py            # PluginUsageInfo（模板里的 plugin 对象）
├── get_plugin_usage.py  # 遍历 get_loaded_plugins() 收集元信息、排序、编号
├── img_generator.py     # 渲染总览图/详情图、缓存优先、失败降级
├── help_cache.py        # 磁盘缓存（meta.json 哈希校验 + PNG）
├── browser.py           # BrowserPool：懒启动常驻 Chromium，空闲自动关闭
├── template/
│   ├── help_template.html    # 总览图模板
│   └── detail_template.html  # 详情图模板
└── requirements.txt
```

## 安装到别的机器人

1. 装依赖：

   ```bash
   pip install -r requirements.txt
   playwright install chromium
   ```

   Linux 服务器上若缺系统库，再执行 `playwright install-deps chromium`。

2. 把整个 `cmd_list/` 目录放进对方的插件目录，例如 `src/plugins/cmd_list/`。
   - 如果对方用 `pyproject.toml` 的 `plugin_dirs = ["src/plugins"]`，放进去就自动加载；
   - 否则在启动文件里加一行：`nonebot.load_plugin("cmd_list")`。

3. 按需改 `config.py` 的默认值（或 `.env` 里用 `CMD_LIST__字段名` 覆盖），
   最常改的是 `bot_name`（帮助图标题）。

4. 给想出现在帮助图上的插件补上 `__plugin_meta__`（没有元信息的插件会被跳过）：

   ```python
   from nonebot.plugin import PluginMetadata

   __plugin_meta__ = PluginMetadata(
       name="签到",
       description="每日签到领积分",
       usage="/签到",
       extra={
           "group": "实用工具",     # 帮助图按组分区，缺省归入"未分组"
           "badge_color": "green",  # green / blue / yellow，None 则不画状态点
       },
   )
   ```

   组名和颜色都是普通字符串，不需要依赖本项目里的枚举；即使塞了 Enum，
   插件也会自动取 `.value`。

## 指令

| 指令 | 说明 |
| --- | --- |
| `/help` | 生成总览帮助图 |
| `/help -n 插件名` | 生成该插件的详情图 |
| `/help -id 3` | 按帮助图里插件前的序号查详情 |
| `/help -refresh` | 清空缓存并重建总览图（仅 `SUPERUSERS`） |

首次 `/help` 会启动 Chromium，比之后慢 1~2 秒；启动时会后台预热一次。
渲染结果落在 `data/help_cache/`（`config.cache_dir` 可改），
`meta.json` 里记录模板与插件列表的哈希，列表或模板变了才重渲染。

## 与源项目的差异

原插件依赖谛听项目内部的 5 个模块，这里全部换成了插件内自包含实现：

| 原来的依赖 | 现在 |
| --- | --- |
| `src.common.plugin_meta` | 本目录 `models.py` 的 dataclass |
| `src.common.rendering.BrowserPool` | 原样复制为 `browser.py` |
| `src.common.permission.check_permission` | 改用 NoneBot 自带 `SUPERUSERS` |
| `src.common.database.current_env_tag` | 去掉多环境隔离，直接读 `config.cache_dir` |
| `src.config.local_config.DiTingData` | 改成插件配置项 `cache_dir` |

另外总览图标题从写死的"谛听bot"改成 `config.bot_name`。

## 排错

- **帮助图发不出来 / 日志报 `Executable doesn't exist`**：没执行 `playwright install chromium`。
- **中文渲染成方块**：容器的 Chromium 缺中文字体，装一个即可，例如
  `apt-get install -y fonts-noto-cjk`（或 `fonts-wqy-zenhei`）。
- **`/help` 没反应**：确认 `COMMAND_START` 包含 `/`，且 `priority` 没被别的插件同优先级抢走。
- **想改样式**：直接改 `template/*.html`，缓存哈希包含模板内容，改完会自动重渲染。
