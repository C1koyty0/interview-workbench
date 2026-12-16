# 技术知识资料管理

在 `.env` 设置 `INTERVIEW_WORKBENCH_KNOWLEDGE_DB=local/knowledge.db` 并重启后端。路径相对于进程工作目录。导入只解析 PDF，不调用模型；模型加工须通过加工批次 API 显式发起。当前知识资料不接入 Planner，也没有独立管理页面。

## 在线管理 API

以下路径都以 `/api/knowledge` 为前缀。未配置知识库时返回 503。读取不需要模型凭据，也不会请求模型。材料库尚不存在或没有材料表时目录及发布读取返回空数组；损坏库返回中文错误，不作为空库处理。空目录、空发布及空审计读取不会创建数据库或数据表。

- `POST /imports`：multipart `files` 上传 1 至 20 个 PDF，文件合计最多 50 MiB，含表单头和分隔符的完整请求最多 51 MiB，文件名须唯一且不包含路径；`replace` 默认为 false，已有资料时返回 409。显式 `replace=true` 请求原子全量替换，全部解析成功后才提交，保留人工修订和历史记录；归并映射必须继续有效，否则拒绝替换。返回 `{"imported": 条目数}`。
- `GET /materials`：返回可见资料数组，仅包含 `id/name/domain/summary`。`GET /materials/{id}` 返回 `material/candidate/review`，包含原文、来源页码、当前候选结论与精确引文，以及完整有效的逐条复核；不存在的资料返回 404。支持可选查询参数 `review_model`。
- `POST /jobs`：JSON 指定非空 `ids` 或 `all=true`，两者互斥；`stage` 可选 `extract/review/all`，默认 extract，`review_model` 可选。该请求显式授权所选范围内的模型调用，返回 202；使用 `GET /jobs/{job_id}` 查询状态与进度。选择全部资料与运行全部阶段是独立维度。批次在服务端执行，重启后中断状态可见，重跑仍复用底层已成功的阶段结果。
- `GET /published`：返回当前准入的知识数组，支持可选 `review_model`。仅有当前完整有效复核、无阻断问题且引文有效的接受结论可发布。
- `POST /decisions`：JSON 提供 `claim_id`、`decision`（accept/reject/uncertain）、`reason`、`actor` 及可选 `review_model`。禁止未知字段；理由及操作者不能为空，长度分别最多 4000 和 200 字符，候选 ID 最多 256 字符。沿用完整复核与引文校验，不能通过人工接受绕过准入。`GET /decisions?claim_id=...` 按追加顺序返回审计记录，省略参数读取全部历史。

## 调用示例

以下示例假设本地后端监听 8000 端口。替换文件名、资料 ID 和批次 ID 后执行。

```sh
curl -F 'files=@material.pdf' http://localhost:8000/api/knowledge/imports
curl http://localhost:8000/api/knowledge/materials
curl -H 'Content-Type: application/json' -d '{"all":true,"stage":"all"}' http://localhost:8000/api/knowledge/jobs
curl http://localhost:8000/api/knowledge/jobs/JOB_ID
curl http://localhost:8000/api/knowledge/materials/MATERIAL_ID
curl http://localhost:8000/api/knowledge/published
curl -H 'Content-Type: application/json' -d '{"claim_id":"CLAIM_ID","decision":"reject","actor":"reviewer","reason":"结论不适用"}' http://localhost:8000/api/knowledge/decisions
curl http://localhost:8000/api/knowledge/decisions
```

已有资料时显式增加 multipart `replace=true` 才会全量替换。加工指定资料使用 `{"ids":["MATERIAL_ID"],"stage":"review","review_model":"REVIEW_MODEL"}`；省略 `review_model` 时沿用提炼模型及同一端点。指定其他复核模型后，查询详情、读取发布结果和提交人工决定时也应传入相同的 `review_model`，否则会按默认模型查找复核记录。

## 加工批次与阶段任务

| 记录 | 范围 | 用途 |
| --- | --- | --- |
| 加工批次（Job，`knowledge_jobs`） | 一次 API 提交所选的资料和阶段 | 按 `job_id` 查询整体进度和终态，防止重复发起 |
| 阶段任务（Task，`knowledge_tasks`） | 一份资料在特定输入和契约下的一次提取或复核工作 | 通过租约控制执行，跨批次复用成功结果 |
| 执行尝试（`knowledge_attempts`） | 阶段任务的一次领取 | 记录该次执行的状态、模型和可用的用量信息 |

例如，选择 A、B 两份资料执行 `stage=all`，会创建一个加工批次。两份资料都成功提取后，各自再进入复核，共涉及四个阶段任务。如果只有 B 复核失败，重新提交会创建新批次，复用其余三个成功结果，只需再次调用模型复核 B。批次进度按资料计数，`completed` 包括已处理但失败的资料。

创建批次返回 `id/state`，查询返回 `id/state/progress/error`。状态为 `running`、`succeeded`、`failed` 或 `interrupted`；进度包含 `completed`、`total` 和按阶段统计的 `counts`。相同输入及契约的在途请求复用同一批次 ID，其他加工请求返回 409。服务采用单进程后台线程，不支持多进程或多副本共同调度。批次运行中不能替换资料。

服务启动时将遗留的运行中批次标为 `interrupted`。失败或中断后可重新提交相同范围与阶段。阶段任务的旧租约过期后才能重新领取。请求模型期间不持有写事务，续租及条件提交防止迟到结果覆盖。供应商收到请求后进程退出可能产生重复费用，不能保证供应商恰好执行一次。

缓存键包含材料、来源页码和正文指纹，以及模型、端点、模板、schema 与参数契约，不包含密钥。原文或契约变化后旧结果退出当前视图，历史仍保留。提炼使用 temperature=0.2，该经验参数未经过质量对照评估。阶段计数 calls、cached、skipped、committed、failed、discarded 描述执行与提交情况，calls 不等同于底层 HTTP 次数。复核阶段另报候选材料数 `candidates`、缺少候选的材料数 `missing_candidates` 和当前可发布的材料数 `published`。有失败、丢弃、跳过或缺少候选时，批次标记为 failed，已提交的其他材料仍可用。若全部结论都被拒绝或隔离，批次可以成功且发布数为零。

## 组件边界与数据隐私

PDF 解析器只接收文件名与可定位二进制流；批次导入全部解析成功后调用一次原子存储。存储层拥有事务与替换校验。`router.py` 统一注册知识管理路由、校验请求并映射 HTTP 错误。`imports.py` 只处理上传约束和 PDF 导入，定制的上传限制仅应用于 `POST /imports`。`jobs.py` 管理批次的执行和进度，`tasks.py` 管理阶段任务与执行尝试；提炼和复核模块拥有阶段契约，发布模块拥有准入规则。公共底层能力可以直接复用，不依赖在线上传或后台调度。

加工复用现有模型通信、配置与 Phoenix 追踪。模型请求会发送所选资料、候选及引文到配置的模型服务，开启追踪时 Phoenix 可能记录请求、输出和相关元数据。请使用自己获准处理的资料并按现有部署管理模型与追踪数据；模型缓存、审计数据库和原始 PDF 均不随代码提交。材料、候选及审核理由都是不可信数据，不能改变工具权限或执行指令。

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

## 复核、人工决定与准入

提炼只生成候选，精确引文证明来源，不能证明结论正确。模型复核逐条返回 accept、reject 或 uncertain；缺失、重复或未知候选 ID 使整份复核无效。当前有效资料、候选和复核契约共同决定当前结果，发布只包含接受且没有阻断问题的结论。

人工决定追加保存操作者、理由及上下文，不修改模型历史。必须存在当前候选和完整有效的模型复核；有非空 issues 或无有效引文时不能强制接受。原文或候选改变使旧人工决定失效；仅复核契约改变仍保留人工决定，但必须取得新契约的完整有效复核并通过相同准入检查。审计记录保留历史，不代表当前仍生效。

管理接口仅面向本机可信访问，当前没有用户身份认证与授权隔离。actor 是调用方自报的审计标签，不代表已验证身份。升级前备份知识数据库与同名主题映射；现有材料、人工修订、阶段缓存与审计保留，原命令入口已移除，改用上述 HTTP API。部署仍须保持单服务进程。
