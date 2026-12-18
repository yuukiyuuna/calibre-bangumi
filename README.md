# Calibre Bangumi 元数据插件

适用于 Calibre 桌面端的 Bangumi 元数据插件，支持漫画、小说的系列主条目、单行本和独立书籍。可获取书名、作者、简介、出版方、发行日期、评分、标签、ISBN、Bangumi ID、系列、卷号和封面。

## 安装与搜索

1. 在 Calibre 6 或更高版本中打开「首选项 → 插件 → 从文件加载插件」，选择 `calibre_bangumi.zip` 并重启。
2. 使用 Calibre 原生的「下载元数据」，或在「首选项 → 工具栏与菜单」把「Bangumi 搜索」加入书库工具栏或右键菜单。使用独立入口时先在书库选中一本书。
3. 「Bangumi 搜索」按书名查询一页，只显示小说、漫画等可写入的单本书籍。查无候选时会尝试用缩短的书名补搜一次。仍无结果时可填写「Bangumi ID」精确查询，例如 `328734`。如果 ID 指向系列，会展开其关联书籍。原生下载使用 `bgm:328734` 标识符，搜索范围可在插件设置中配置。
4. 「Bangumi 搜索」会保留同名候选，可在插件设置中启用「为重名候选添加类型后缀」。按书名搜索时，点击「写入所选条目」后才会读取该书的详情和系列信息。写入时可同时下载该书的封面。Calibre 原生下载会按自身规则合并同名且同作者的候选。

搜索时可在标题后附加卷号，例如 `义妹生活 2`、`義妹生活 (2)`、`义妹生活 第2卷`。插件从 Bangumi 条目的标题识别卷号，包括可与系列名对应的罗马数字。系列归属唯一且卷号明确时一起写入系列名和卷号，否则保留书库原值。

## 语言

「Bangumi 搜索」优先读取书库所附 EPUB、AZW3、AZW、MOBI、PRC、AZW4 或可读取的 KFX 的内嵌语言。多格式语言冲突时，先取与已有书库语言一致的格式，否则按上述格式顺序选取。文件无有效语言时，先用书库语言，再从书名推断中、日、英、韩。纯汉字优先采用明确的 Bangumi 语种标注，其余归中文。纯数字、纯符号和无法判断的混合书名保留未确定。

「Bangumi 搜索」写入标题、简介和系列名时，只使用与书籍语言匹配的信息。缺少对应语种时保留书库原值，不用其他语言或 Bangumi 原文填补；作者、日期、出版社等字段仍按现有规则写入。独立入口会把识别到的语言写入书库。原生下载可以根据传入书名选择语种，其行为不受此限制。

## Access Token 和代理

在「首选项 → 下载元数据 → Bangumi → 配置所选来源」打开插件设置。

- 将 Bangumi 个人访问令牌填入 `Bangumi Access Token`。留空可匿名搜索普通条目。需要搜索 NSFW 条目时，使用具有相应权限的令牌并勾选「包含 NSFW」。令牌保存在 Calibre 本地插件配置中，在界面上以掩码显示。[获取令牌](https://next.bgm.tv/demo/access-token)
- 「代理」留空时使用系统代理和绕过规则。填写代理地址后，Bangumi 的搜索、详情、条目关系和封面都使用该代理。支持 `http://主机:端口`、`socks5://主机:端口` 和 `socks5h://主机:端口`。SOCKS5 在本机解析目标域名，SOCKS5h 由代理解析。两种 SOCKS5 地址都可以在主机前加上 `用户名:密码@`，凭据中的 `@` 等 URL 保留字符可用百分号编码，例如 `%40`。

插件使用 Bangumi v0 API。相关项目包括 [Bangumi API](https://github.com/bangumi/api)、[calibre-douban](https://github.com/fugary/calibre-douban) 和 [calibre-web-bgm](https://github.com/JeffersonQin/calibre-web-bgm)。

## 自定义列

1. 在 Calibre 的「首选项 → 添加自定义列」里创建要写入的列，记下以 `#` 开头的查找名。例如创建文本列「插画师」，查找名为 `#illustrator`。
2. 从 Calibre 首选项的「杂项」打开配置目录，在其中的 `plugins` 文件夹保存 `bangumi_custom_fields.py`。例如，可以从 Bangumi 条目的资料框提取插画师。

   ```python
   from calibre_plugins.bangumi_metadata.bangumi import infobox_values


   def get_custom_fields(subject_data):
       illustrators = infobox_values(subject_data, "插图", "插画", "插畫")
       return {"#illustrator": "、".join(illustrators)}
   ```

3. 在 Bangumi 来源设置里勾选「写入自定义列」。在「Bangumi 搜索」中选择条目并点击「写入所选条目」时，插件会在保存标准元数据后读取并执行该文件。开关默认关闭。修改脚本后，下次写入即可应用。设置上方的「要下载的元数据字段」只列出插件声明的标准字段。

`get_custom_fields(subject_data)` 接收选中条目的 Bangumi API 详情，返回以查找名为键的字典。可以在同一个文件里加入任意多个字段，并按列类型返回值，例如文本列返回字符串，多值文本列返回字符串列表。省略字段或返回 `None`、空白文本、空列表时会保留原值，`0` 和 `False` 可以正常写入。当前书库中尚未创建的列会被直接跳过。脚本报错、查找名格式错误、列只读或写入失败时，保存后的提示会列出原因。

## 验证

运行 `python -m unittest discover -s tests -v` 验证搜索、卷号、语言推断、NSFW 筛选和代理隔离。

在隔离的 Calibre 配置中加载安装包后，可运行 `calibre-debug -e tests/verify_calibre.py -- sample.azw3` 检查安装、重名选择、语言读取和书库写入。把 `sample.azw3` 换成内嵌英文语言字段的 AZW3 样本。
