# 本地技术知识库

在仓库根目录用现有 Python 环境运行以下命令。目录仅扫描当前层的 PDF，默认生成已被 Git 忽略的 `local/knowledge.db`。导入不联网，也不调用模型。

```sh
.venv/bin/python -m backend.knowledge "/path/to/pdfs"
```

在 `.env` 设置 `INTERVIEW_WORKBENCH_KNOWLEDGE_DB=local/knowledge.db` 并重启后端即可启用查询。自定义位置时，导入使用 `--database`，配置指向同一文件。路径相对于进程工作目录。未配置时返回空列表，显式指定的库缺失或损坏时抛出错误。查询结果若由上层传入模型，所选材料会发往模型服务，请先确认材料可用于该用途。

## 通过模型整理后用于规划

解析只生成原始材料。配置好项目模型并确认允许发送所选技术资料后，从 raw_library() 选择原始条目或归并后的主题 ID，先用少量样本检查。下列命令的 ID 为示意值。

```sh
.venv/bin/python -m backend.knowledge_analysis --database local/knowledge.db --ids ID1 ID2
```

显式传入 `--all` 可处理全部待处理条目，逐条写入，可能产生大量费用。命令使用应用凭据和模型配置，仅将领域、题名、正文作为用户材料提交。整理指令和输出结构随程序版本维护。DeepSeek Flash 官方端点在此任务关闭扩展推理。原始材料指纹和提示哈希决定复用，记录响应模型和用量。相同输入的有效或待复核结果不重复发送，仅重跑失败项。切换模型不会强制刷新已有结果。模型拒答、截断、结构错误或引用无法逐字定位时记为 failed。

`analyses` 表保留模型提炼的名称、摘要、技术要点、对应引文与疑点。ready 表示结构校验通过且模型未报告疑点，仍需另行核实技术准确性。review 项默认整体隔离，复核后可通过 `backend.knowledge_analysis.accept_claims(path, row, [1, 3], reason)` 明确选取第 1、3 个要点。row 取自当前 `raw_library()`，path 为知识库 Path。选择与原因保存在 `claim_reviews`，只向规划器提供通过复核的要点和对应引文，排除整条原摘要。未处理、无可用要点和过期结果均不可用。没有合格知识时，规划器仍可依据简历及已启用的能力档案规划。

## 导入和复核

有分层书签的资料按第二层题目或小节切分，保留更深层子标题正文。单层书签按标题切分。没有书签时识别单独占一行的「小标题」。文件名按 NFC 规范化，文本按 NFKC 规范化。书签匹配允许空白差异，字形错乱时尝试用行首题号定位。无法定位的书签会打印页码并跳过，部分内容可能并入前一节。空正文不入库。没有 PDF、任一文件没有可识别条目或解析异常时中止，保留上次成功导入的数据。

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

`planning_library()` 只向规划器提供经整理的材料。原始归并由 `raw_library()` 完成，合并正文并保留各来源和页码。原始目录与 read 接口保持独立。未整理条目仍使用原资料 ID。重名不代表等价，归并前需核实主题和适用版本。重复绑定、来源失效或标识冲突会阻止生成。资料改版后可更新 sources 保留知识点 ID。新增归并不会追溯改写旧场次的关联。
