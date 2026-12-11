# 统一 PromptSupplier 设计与实施契约

日期：2026-11-26。本文定义提示词供应的组件职责与运行契约。

关联：[项目设计](../design.md)、[可观测性与 Phoenix](../ai-interview/observability.md)、[面试计划](../ai-interview/plan.md)。

## 1. 已确认方向与范围

所有业务通过统一 PromptSupplier 获取提示词，默认实现为 PhoenixPromptSupplier。其他 supplier 有实际需求时再实现并通过配置加载；本期不提前实现其他平台、不建立动态插件发现系统。模型调用仍经过现有 LLM 通信层，模型服务端点、模型名和凭据继续使用现有配置。

本契约替代旧文档中“Phoenix 只管理迭代，运行提示词仍以代码为来源”的阶段性安排。Phoenix 成为默认运行提示词来源；Git 仅保留最终发布模板作为初始化与离线回退资源，以及运行代码、设计和测试。候选提示词、逐轮实验输出及评测数据留在 Phoenix 或本地忽略目录，不纳入项目 Git。

本期迁移提示词加载，保留现有业务输出、模型参数、有限重试、计划复用和接口行为。评分细则隔离、中立追问、主问题减负及点评证据区分另作 feature，不混入本次机械迁移。数据标注和质量对照评测等待用户补充真实测试样本，不作为 supplier 接入的前置条件。

## 2. 分层与返回契约

调用关系：业务 → 统一提示词加载服务 → PromptSupplier（默认 Phoenix）→ 模板快照 → 业务渲染/上下文编排 → ChatRequest → 现有 complete。

| 层 | 职责 |
| --- | --- |
| PromptSupplier | 按稳定名称和标签或不可变版本读取模板；将平台响应转换为统一快照；不读取简历、答案或数据库业务状态 |
| 统一加载服务 | 根据配置选择 supplier，校验模板契约、缓存和回退；提供依赖注入入口供测试替换 |
| 模板渲染 | 替换声明的文本变量，不执行任意代码，不递归解释变量值；支持安全传递 JSON、中文和花括号 |
| 业务 | 提供动态数据、插入角色历史和多模态块，选择模型及参数，解析和校验输出，管理任务生命周期 |
| LLM 通信 | 发送已组装的消息，保留现有协议和网络重试行为；不访问 Phoenix |

统一快照至少包含：逻辑名称、supplier 标识、平台 prompt 标识、不可变版本 ID、模板消息、变量名称与必填约束、内容哈希。加载结果另记录选用标签、实际来源（远端/缓存/内置发布资源）及是否降级。快照不得包含模型或 Phoenix 凭据，不得通过候选人公开 API 返回。

哈希基于规范化模板内容及变量契约计算；渲染后请求的哈希可另记，不能把动态 system 哈希当作模板版本。模板变量缺失、角色/内容格式不合法或不支持的模板形式均须明确失败，不能默默生成空字符串。额外变量、平台模板格式和具体 Python 签名在实现时固定并以测试覆盖。

system 与 user 中的静态指令均纳入管理；图片块、用户正文、时间、历史消息等动态数据由业务保留类型和顺序后组装。不把模板变量值当指令执行。模型参数默认沿用代码侧现有设置；本期不允许 Phoenix 模板覆盖模型、端点、凭据、重试上限或业务 JSON schema。

## 3. 模板清单

当前目录覆盖简历分析、计划、面试、评审、连接测试与共享修复模板。平台 OCR/提题、文档提题、题库润色及单题点评模板已移除，不再参与初始化；既有 Phoenix 版本与本地缓存不自动删除。

| 稳定名称 | 用途 / 迁移来源 |
| --- | --- |
| resume-deep-dive | resumes.RESUME_SYSTEM |
| resume-optimization | resumes.OPTIMIZATION_SYSTEM |
| resume-interview-plan | interview_plans.PLAN_SYSTEM 与来源快照输入；沿用现有逻辑名称 |
| interview-turn | interview_context.SYSTEM、开场与时间/收尾指令；保留历史角色及 JSON 契约 |
| interview-assessment | interview_reviews 的整体/维度评分规则 |
| interview-question-review | interview_reviews 的逐题点评规则，与整体评分分别固定版本 |
| model-connection-check | api.test_model_connection 的固定连通性请求 |
| structured-json-repair | structured_output.chat_json 的重试追加指令；记录与基础模板两个版本 |

模板拆分的工程细节可调整，但不得遗漏静态指令。迁移前后以合成数据比较实际消息、角色顺序和参数，确认无意外语义变化。

## 4. 版本选择与冻结

默认 supplier 配置为 phoenix，默认发布标签为 production；可显式选择不可变版本用于验证。发布标签可以移动，实际执行必须记录解析到的不可变版本及内容，不能只记 latest/production。

- 单次任务在开始时获取模板；同一任务内的网络重试与格式修复不重新解析发布标签。修复模板在首次请求前一并固定。
- 简历分析各分支在派发前固定各自版本；只重试失败分支时使用其已固定版本。
- 面试计划在预留任务时冻结模板与渲染输入，沿用现有 prompt_snapshot 语义；有效历史计划复用不触发重新生成。
- 面试首问准备前固定 interview-turn，后续每轮继续使用该快照；动态时间与对话仍逐轮更新。已结束会话保存可追溯引用，不因此增加刷新续面能力。
- 结束点评时冻结 assessment/questions 两份模板，之后后台执行、并行任务及失败部分重试均使用各自冻结快照。已成功部分不重算。
- 持久任务保存快照及版本引用，使进程重启、标签移动或缓存清理后仍可重试。旧记录没有平台版本时标记 legacy，保留原本地版本/快照；不得把当前 Phoenix 版本冒认为历史版本。已有冻结快照优先执行，旧记录缺失信息按兼容分支补足并记录来源。

冻结发生在可控任务边界，远端网络读取不应持有 SQLite 写事务或全局会话锁；通过预加载及事务内绑定快照处理并发，防止引入长锁。

## 5. 缓存、初始化与故障

新任务默认先请求 Phoenix 的发布版本，采用短超时和有界请求次数；本期不增加标签 TTL 缓存，新任务发布生效不依赖进程重启。已固定的版本在任务中直接使用。统一层将成功获取且通过业务模板契约校验的版本按 supplier、部署实例、名称和选择器隔离，原子保存到 `data/prompt-cache/`，不缓存用户正文或渲染后的业务输入。

| 情况 | 行为 |
| --- | --- |
| 发布标签正常 | 校验并固定远端快照，更新最后可用缓存 |
| 网络超时/服务不可用 | 使用同一选择器的最后可用缓存；无缓存时使用匹配的内置发布模板；记录降级来源 |
| 提示词/标签不存在，鉴权失败，模板不合法 | 明确加载失败，不静默用旧版掩盖发布或配置错误 |
| 显式不可变版本请求 | 仅允许回退到精确匹配版本的缓存；不得替换成其他发布版本 |
| 无可用回退 | 该业务任务明确失败，遵循原有答案保留和重试路径；不阻塞无关页面/任务 |
| 模型连接测试 | 同一入口，Phoenix 不可用时可用内置最小测试模板，以便独立检查模型服务 |

提供显式、幂等的初始化/同步命令，将仓库最终模板注册到 Phoenix。已存在的模板/发布标签不覆盖；创建或移动 production 标签必须由明确发布操作完成，不在应用启动或普通读取中进行。首次部署由 Compose 的一次性 `prompt-init` 服务在 Phoenix 健康后执行 `bootstrap`：仅创建并发布缺失模板，再读取全部 production 验证契约。已有条目缺标签或契约错误时失败，已有标签不自动移动。部署模型元信息默认使用仓库声明的 DeepSeek（deepseek-flash），允许环境配置覆盖，不依赖业务数据库或密钥；自定义端点可显式指定提供商。应用运行路径只读 Registry。回滚通过发布标签指向旧版本，只影响新任务。

初始最终模板在迁移时保持现有文本；后续只有确定发布的模板同步为 Git 内发布快照，不导出候选和逐次实验历史。Phoenix 数据卷另行备份，不把回退资源视为完整 Registry 备份。

配置采用现有 INTERVIEW_WORKBENCH_ 环境前缀，新增 supplier 名称、Phoenix Registry 基址及发布标签等配置；Trace 开关与提示词加载配置独立，关闭 Trace 不关闭 Phoenix supplier。未知 supplier 启动配置报错；未来新增实现通过显式工厂映射按需加载，不提前引入其他平台依赖。保持本机访问与凭据脱敏约定。

## 6. 可追溯与验证

### 提示词生命周期

归档沿用 Registry 的 `metadata.lifecycle=archived` 与 description 说明，记录替代入口；这是管理标记，不是删除或禁止读取。保留不可变版本、原标签、历史实验与冻结快照，页面仍可能列出归档项。内置发布资源中的兼容模板仍保留，归档不改变运行时回退或历史重试行为。

当前 Agent 新任务使用 `resume-agent-questions`、`resume-agent-criteria`、`interview-agent-tools-turn`、`interview-review-eligibility`、`interview-main-question-review`、`interview-review-summary`。旧入口替代关系如下：

| 归档入口 | 当前入口 |
| --- | --- |
| resume-interview-plan | resume-agent-questions + resume-agent-criteria |
| resume-interview-questions | resume-agent-questions |
| resume-interview-criteria | resume-agent-criteria |
| interview-turn | interview-agent-tools-turn |
| interview-assessment | interview-review-summary |
| interview-question-review | interview-main-question-review |

旧`interview-agent-turn`已由`interview-agent-tools-turn`替代，但尚未修改其Registry归档标记；旧版本与标签仍保留。

OCR、题目提取与润色、练习点评、简历双路分析、连接测试和共享 JSON 修复仍有业务调用，不随面试 Agent 迁移归档。简历点评裁判与面试业务提示词职责不同，继续保留其独立测评入口。

每次调用记录名称、supplier、不可变版本、模板哈希及加载来源；共享修复单独关联，兼容重试继承原引用。业务结果/任务快照保留引用，不要求 UI 展示内部模板。Trace 失败不影响业务；模板加载失败按第5节处理，不能与 Trace 故障混为一谈。

必要验收：默认/未知 supplier、变量渲染、Phoenix 读取与校验、缓存隔离与损坏、初始化幂等、离线回退、精确版本不串用、标签移动不影响在途任务、持久重试/legacy 兼容、并行分支、全部业务迁移、多模态与历史不变、元数据传递及脱敏。测试使用模拟 Phoenix/模型，不依赖本机账号和数据。

完成共享调用迁移后运行全量 pytest、前端 build 和 git diff --check。本机 Phoenix 可用时以合成模板做 Registry 读写/固定版本验证；不移动已有生产标签，不调用真实模型，不上传历史对话。运行验收和语义质量评测分别报告，不把格式测试当质量改善证明。

## 7. 实施阶段、提交与 review 门槛

用户已确认本文及本地 plan/progress，从 S1 开始，每个 feature 完成相应检查并提交独立 commit，随后更新本地 progress 中的 commit、检查和下一步。不自动 push。

| 阶段 | 交付 | 建议提交主题 |
| --- | --- | --- |
| S0 | 本文、入口文档同步、本地 plan/progress；已 review | docs: define prompt supplier contract（如需提交本轮文档，只包含本轮 diff） |
| S1 | 接口、快照、渲染、配置工厂、依赖注入与测试 | feat: add prompt supplier contracts |
| S2 | Phoenix 适配、缓存/回退、最终模板资源、初始化命令与测试 | feat: load versioned prompts from Phoenix |
| S3 | 提取/OCR/润色/练习/简历/连接测试及修复指令迁移；持久快照兼容 | feat: migrate content workflows to prompt supplier |
| S4 | 面试计划/轮次/并行点评迁移、版本冻结和持久重试 | feat: freeze supplier prompts for interview workflows |
| S5 | 完整 Trace 元数据、全量回归、运行说明及合成 Registry 验收 | feat: trace prompt supplier versions |

实施前核对已有未提交修改，按文件和 hunk 暂存，仅提交本 feature 内容，不混入之前的计划复用改动或截图。迁移字段保持已有 SQLite 数据；必要新增字段通过版本化迁移和升级测试。具体函数命名、字段落点与缓存文件格式由实现确定；若需改变上述行为或范围，先更新设计并提出差异。


## 8. 实施记录（2026-11-26）

统一入口为 `backend/prompts/loader.py`，不可变快照及安全渲染为 `backend/prompts/contracts.py`；Phoenix REST 适配在 `backend/prompts/phoenix.py`，显式初始化/发布/导出入口为 `python -m backend.prompts.registry`。当前只实现 Phoenix supplier，无平台自动发现或新增 SDK 依赖。

发布资源为 `backend/prompts/templates/published.json`，包含 19 份模板。Phoenix MUSTACHE chat 模板的 `metadata.interview_workbench` 保存名称、提示词标识、消息 slot 顺序和变量契约。初版只支持简单文本替换；多模态和角色历史仍由业务组装。请求携带独立 prompt_refs，不混入模型参数。Trace 分别记录模板版本/哈希、实际 system 内容哈希及修复模板引用。

SQLite v8 增加 SearchRun、PracticeAttempt、ResumeVersion、ExtractionRun、InterviewSession 的内部快照；v9 增加 Question 润色快照。旧计划直接使用原 prompt_snapshot 并记 legacy；旧点评没有模板时使用明确标为 legacy 的发布资源，不冒认当前 Phoenix 版本。旧的简历/练习/文档任务在首次执行新调用时绑定实际使用模板，不回填既有成功结果。

结束面试时先停止输入，释放会话锁，再获取两路点评模板；加载失败也保存对话和失败子任务，可后续重试。模板网络读取不持有 SQLite 写事务；初始化由部署入口在业务服务启动前执行，FastAPI 生命周期与普通读取不执行发布。所有候选人 API 继续排除模板快照。

本机 Phoenix 21.0.0 合成模板创建、标签读取和精确版本读取已通过。实际 API 要求 invocation_parameters.openai 对象；缺失提示词的版本列表返回空数组，适配器及初始化回归测试已覆盖。13 份运行模板已通过显式 initialize --publish-new 首次创建，未覆盖已有发布标签；逐份读取确认来源 remote，未调用真实模型或上传历史对话。

数据标注、质量对照、评分细则隔离和提问行为改动仍在后续范围，本次不宣称语义质量改善。完整验证结果及 feature commit 见本地 progress。

最终验证：全量后端测试、前端构建、空白检查及真实 Phoenix Registry（合成标签移动/精确版本、13 模板读取、重复初始化）通过。具体计数及提交见本地 progress；未做真实模型质量验收。
