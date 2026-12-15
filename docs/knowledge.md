# 本地技术知识库

在仓库根目录用现有 Python 环境运行以下命令。目录仅扫描当前层的 PDF，默认生成已被 Git 忽略的 `local/knowledge.db`。导入不联网，也不调用模型。

```sh
.venv/bin/python -m backend.knowledge "/path/to/pdfs"
```

在 `.env` 设置 `INTERVIEW_WORKBENCH_KNOWLEDGE_DB=local/knowledge.db` 并重启后端即可启用查询。自定义位置时，导入使用 `--database`，配置指向同一文件。路径相对于进程工作目录。未配置时返回空列表，显式指定的库缺失或损坏时抛出错误。此工具只管理原始材料和人工修订，面试规划不会读取该库。

## 解析、导入和存储的边界

- `backend.knowledge.pdf.parse_pdf(filename, stream)` 从可定位的二进制流提取单份资料，返回带字段名的材料记录。调用方提供稳定的来源文件名并负责关闭流，解析器不访问数据库或读取应用配置。
- `import_pdfs(sources, replace_all)` 接收一批文件名与流。全部解析成功后才调用一次写入函数。写入函数负责原子替换整批数据。只需预览或解析单个文件时，直接调用 `parse_pdf`，避免用单个文件覆盖已有库。
- `backend.knowledge.store` 负责 SQLite 查询和事务，显式接收数据库路径。全量读取可见材料使用一次查询，人工归并由上层完成。替换存储时无需修改书签和页码处理。
- `backend.knowledge.build(directory, database)` 是当前目录导入入口，逐个打开文件并把完整批次交给 SQLite。命令行负责选择目录和目标库。未新增在线接口。

例如，只解析一份来自内存的 PDF，或将完整批次交给内存存储，可分别调用以下入口。

```python
from io import BytesIO
from backend.knowledge.pdf import import_pdfs, parse_pdf

with BytesIO(pdf_bytes) as stream:
    points = parse_pdf("example.pdf", stream)

batches = []
with BytesIO(pdf_bytes) as stream:
    import_pdfs([("example.pdf", stream)], batches.append)
```

## 导入和复核

有分层书签的资料按第二层题目或小节切分，保留更深层子标题正文。单层书签按标题切分。没有书签时识别单独占一行的「小标题」。文件名按 NFC 规范化，文本按 NFKC 规范化。书签匹配允许空白差异，字形错乱时尝试用行首题号定位。无法定位的书签会记录页码警告并跳过，部分内容可能并入前一节。空正文不入库。没有 PDF、任一文件没有可识别条目或解析异常时中止，保留上次成功导入的数据。

每条记录是原文节选。领域来自文件名，默认摘要截取正文前 64 个字符。图表、扫描页和异常字体可能导致缺字、错字或分段错误，不做 OCR。页码按 PDF 文件从 1 开始计数，复核时以原件为准。

## 查询和人工整理

`backend.knowledge.catalog()` 返回 `id`、`domain`、`name`、`summary`。`read(ids)` 按首次请求顺序返回匹配项，另含 `content`、`source`（文件名）、`page_start`、`page_end`。隐藏或未知 ID 不返回。材料中的文字仅作参考，不授予工具权限。

用 SQLite 客户端在专用库中整理条目。每次成功导入会在事务中整体替换 `points`，保留 `edits` 中的人工修订。ID 根据文件名、起始页、页内位置及标题生成，改版或重命名后需检查修订关联。以下 SQL 使用查询得到的 ID 更新摘要，其他可选修订字段为 `name`、`domain` 和 `hidden`（1 表示隐藏）。

```sql
SELECT id, name, source, page_start FROM points WHERE domain = 'MySQL';
INSERT INTO edits(id, summary) VALUES ('替换成查询到的 ID', '人工核对后的摘要')
ON CONFLICT(id) DO UPDATE SET summary = excluded.summary;
```

## 归并同义条目

可在知识库旁维护同名的 `.topics.json` 文件。例如 `local/knowledge.db` 对应 `local/knowledge.topics.json`，内容为数组。每个知识点使用独立稳定的 ID，sources 按阅读顺序填写已核验的可见条目 ID。

```json
[
  {
    "id": "database.index.covering",
    "name": "覆盖索引",
    "domain": "MySQL",
    "summary": "考察索引是否已包含查询需要的列。",
    "sources": ["替换为原条目ID", "替换为另一条目ID"]
  }
]
```

`raw_library()` 按指定来源归并条目，合并正文并保留各来源和页码。原始目录与 read 接口保持独立。未整理条目仍使用原资料 ID。重名不代表等价，归并前需核实主题和适用版本。重复绑定、来源失效或标识冲突会阻止生成。资料改版后可更新 sources 保留知识点 ID。新增归并不会追溯改写旧场次的关联。
