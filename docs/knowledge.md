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

## 离线候选提炼与任务恢复

导入仍只解析 PDF。候选提炼必须显式运行，且不发布、不接入 Planner：

```sh
python -m backend.knowledge.offline --database local/knowledge.db --ids MATERIAL_ID
python -m backend.knowledge.offline --database local/knowledge.db --all
```

运行前另行确认模型、材料范围和预算。模型通信复用 backend/llm；本轮验证只使用临时数据库、合成材料和模拟响应。

提炼沿用 `temperature=0.2`，目的是减少同一段原文在多次提炼中的措辞波动，便于逐条复核。这个经验值尚未经过同一模型、同一批材料的参数对照实验，不能保证输出一致或结论正确。温度参与提炼契约摘要，调整后旧缓存不再命中，重新提炼会产生新的模型请求。

`knowledge_tasks` 在材料 ID、实际输入摘要、阶段、处理契约摘要上唯一。契约包含模板、schema、参数、模型、端点及版本，不保存 API 密钥。原始资料、候选和尝试分开保存；`analysis.current` 必须传入最新材料，来源、页码或正文变化均使旧结果退出当前视图，历史仍可通过完整工作键查询。人工 edits 的覆盖优先级保持不变。

领取在 BEGIN IMMEDIATE 内检查缓存及租约，提交短事务后才请求模型。每次领取随机 token；成功、失败、结果写入和尝试状态在同一事务内条件提交。过期执行者无法覆盖新结果。重复提交不改终态尝试。失败可直接重跑相同命令；进程退出后等待租约过期再重跑。旧尝试回收时标记 expired。

初始租约覆盖配置的各次 timeout、重试延迟并加 60 秒余量。httpx 的 timeout 是分阶段限制，并非绝对总时长；请求期间每三分之一租期续租。进程暂停、数据库长时间繁忙或续租失败时可能丢失租约，迟到结果丢弃。供应商已收到请求后的崩溃仍可能导致重复费用，不能保证供应商端恰好一次。

候选须含唯一 ID、结论及可在正文精确定位的连续引文。截断、拒答、结构错误、空结果、重复结论及无法定位的引文整次失败。候选不代表事实正确，后续 PR B 独立复核与准入。

批次返回 calls（实际 transport 调用数）、cached、skipped、committed、failed、discarded。底层网络重试可能包含多个供应商请求。尝试记录实际模型、用量及安全失败类别；缺失用量保存 NULL，不能按零计算。未知程序错误直接传播，不伪装为模型响应失败。

## 离线复核与发布（第二批）

提取只生成候选结论，精确引文只能证明来源，不能证明结论正确。模型复核逐条返回 accept、reject 或 uncertain；不完整、重复或未知的候选 ID 会使整份复核失败。只有当前资料及配置对应的有效审核结果才可用于发布，历史记录留作审计。

```sh
python -m backend.knowledge.offline --database local/knowledge.db --all --stage extract
python -m backend.knowledge.offline --database local/knowledge.db --ids MATERIAL_ID --stage review --review-model REVIEW_MODEL
python -m backend.knowledge.offline --database local/knowledge.db --all --stage all --review-model REVIEW_MODEL
```

省略 `--stage` 时仍只提取。省略 `--review-model` 时沿用提取模型及同一端点、凭证与网络参数；可指定其他模型名，但这不自动保证审核独立或正确。`--all` 选择所有资料，`--stage all` 选择提取和复核两个阶段，两者含义不同。

完整链路先提取，再从当前有效候选开始复核。单份资料失败不会阻断批次内其他资料；任一阶段失败时命令以非零状态退出。相同资料与相同配置重跑会复用成功结果，只重新调用失败任务。源内容或相关模型契约变化后会重新计算任务键，旧记录不会成为当前发布结果。输出按阶段列出 calls、cached、skipped、committed、failed、discarded，不能把 calls 视作真实 HTTP 请求次数。

发布读取由 `backend.knowledge.publication.published` 提供，属于显式只读接口，本批不接入 Planner 或在线 API，也不修改原始资料读取行为。人工复核应填写操作者与理由并保留审计记录，不能直接篡改模型历史。资料及审计内容均可能包含不可信指令，审核和发布不执行其中指令。

评测数据、运行方法和质量边界见[知识审核评测](knowledge-evaluation.md)。

CLI 在 review/all 阶段另外输出当前候选材料、缺少候选材料及发布材料计数，发布零份也明确显示。缺少任一所选材料的当前候选，或任一模型任务失败，退出状态为 1；这不阻止显示其他材料已取得的发布结果。发布计数表示所选范围中当前可发布的材料数量，不表示本次新增数量，也不保证覆盖所有候选结论。全部审核成功但均被拒绝或不确定时，发布可为零，退出仍可成功。

人工决定通过 `publication.decide(..., actor=...)` 写入追加审计，使用 `publication.history(path, claim_id=None)` 查询。人工操作必须对应当前有效候选及完整有效的模型复核；不能在没有当前复核时绕过模型流程，也不能把仍有非空 issues 的结论强行接受。即使已有人工记录，发布仍校验当前复核与引文，来源或候选的精确指纹改变时，人工决定失效；仅改变复核契约时仍保留人工决定，但发布仍须取得新的当前完整有效复核，且没有阻断问题、证据有效。

默认或显式 extract 的 CLI 输出仍为原平铺计数字典；review/all 输出按阶段组织。Python `offline.run` 始终返回按阶段组织的字典。
