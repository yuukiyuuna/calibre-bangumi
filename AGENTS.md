# calibre-bangumi

本项目为 Calibre 6 及以上版本提供 Bangumi v0 书籍元数据插件，支持小说、漫画的系列条目、单行本和独立书籍。用户安装和配置见 `README.md`。

## 模块与职责

- `__init__.py` 是 Calibre 插件入口。`BangumiMetadata` 同时注册元数据来源和独立工具栏操作，在这里声明选项、管理 ISBN 到 Bangumi ID 及 ID 到封面的缓存，并通过 `candidate_metadata()` 把 `Subject` 转成 Calibre `Metadata`。
- `bangumi.py` 是业务层，只依赖 Python 标准库。`BangumiClient` 负责 API、认证、代理、请求取消和封面下载。`Subject` 封装原始条目、别名、语种和系列关系。`find_subjects()` 负责按 ID 精确查询，或按标题搜索、扩展系列关系、补齐详情和排序。
- `gui.py` 提供 Qt 配置和「Bangumi 搜索」对话框。它读取电子书内嵌语言，将搜索与封面下载放到后台线程，并在用户确认后通过 `write_selection()` 写入当前书库。
- `custom_fields.py` 加载用户配置目录中的 `plugins/bangumi_custom_fields.py`。用户脚本的 `get_custom_fields(subject_data)` 接收原始 Bangumi 详情，返回以 `#查找名` 为键的字典。此模块校验目标列，通过 Calibre 数据库 API 写入，并把列名和失败原因返回给对话框。

## 入口与数据流

1. **Calibre 原生「下载元数据」** — `BangumiMetadata.identify()` 执行 `candidates()` 和 `candidate_metadata()`，把结果放入 Calibre 队列。Calibre 负责合并候选和应用结果，并通过 `download_cover()` 获取封面。Bangumi 标识符使用 `bgm`。
2. **独立「Bangumi 搜索」** — `BangumiAction` 读取选中书籍和书库 API。对话框取得文件语言并复用候选搜索，保留同名结果。重名类型括注仅用于显示。用户点击「写入所选条目」后，`write_selection()` 应用字段设置，校验后的封面随标准元数据一同写入。仅在标准元数据保存成功且「写入自定义列」已开启时，才运行自定义脚本。缺值保留原值，扩展错误在保存后单独提示。对话框确认后刷新书库视图。

维护元数据转换时，注意独立搜索优先使用内嵌语言，缺失时回退到书库语言和标题推断。仅在系列归属唯一且卷号明确时写入系列和卷号。来源候选的评分量表为 0–5，独立入口写入数据库时转换为 0–10。

## 版本与发布标签

- `__init__.py` 中的 `PLUGIN_VERSION` 使用两段整数元组，例如 `(1, 0)`，供 Calibre 显示为 `1.0`。不要为了匹配 Git 标签把它改成三段式。
- Git 发布标签使用 `v主版本.次版本.0` 三段式，例如 `v1.0.0`；末段固定为 `0`，前两段必须与 `PLUGIN_VERSION` 对应。Gitea 和 GitHub 发布工作流会校验此规则。

## 验证与打包

- 运行 `python -m unittest discover -s tests -v`。这组测试覆盖搜索、语言、系列卷号、NSFW 和代理，使用模拟 API 与本地测试服务器。
- 在隔离的 Calibre 配置中安装 ZIP 后，从仓库根目录运行 `calibre-debug -e tests/verify_calibre.py`。这组测试使用临时书库，覆盖插件加载、设置、候选展示和标准及自定义列写入。可追加 `-- sample.azw3` 验证英文 AZW3 的内嵌语言读取。
- 安装包为 `dist/calibre_bangumi.zip`。包内的空标记文件 `plugin-import-name-bangumi_metadata.txt` 注册 `calibre_plugins.bangumi_metadata` 导入名称。先创建 `dist` 目录，再从仓库根目录打包以下文件，保持它们位于 ZIP 根层级。

  ```text
  python -m zipfile -c dist/calibre_bangumi.zip __init__.py bangumi.py gui.py custom_fields.py plugin-import-name-bangumi_metadata.txt README.md LICENSE
  ```
