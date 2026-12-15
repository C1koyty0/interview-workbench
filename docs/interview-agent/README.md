# 面试 Agent 设计入口

已实现单一interviewer agent自主选择maintain_state维护考察状态或advance推进面试，使用共享编排层限制预算和修正；已接入考察快照、统一点评资格、主问题并行评审后汇总，以及决策/执行与缓存遥测；现阶段不做上下文压缩。规划可启用[自主选材](../planner-agent.md)，从[本地知识库](../knowledge.md)及[能力档案](../profile.md)读取材料。文档只保留有效结论，历史由 Git commit 管理，不维护讨论或决策日志。

- [核心设计](design.md)：职责、最小状态与暴露方式、自主工具循环、最小反馈、当前实现差异及剩余契约；基础考察与项目追问已调整仓库模板及来源契约，真实质量验证待完成。
- [质量要求](quality-requirements.md)：真实样本暴露的问题与验收依据；本次重点为问题组织与追问边界，评分标准暂不作重点调整。
- [测评契约](evaluation.md)：计划、逐轮决策和主问题点评的测评边界、标注与对照方式；专项测评尚待建设。
- [执行底座评估](runtime-evaluation.md)：Pi Core的接入基础、职责边界和剩余验证；生产执行循环尚未切换。
- [既有运行设计](../ai-interview-design.md)：已实现行为与现有契约；Agent 接入后的差异以本目录核心设计为准。

继续工作时以核心设计为准，不重新打开已确认的原则，当前使用目录筛选与子串查询，未接入向量检索。

本地证据和工作计划位于 Git 忽略的 `local/evaluations/interview-agent/`：handoff.md 为接续入口，runtime-integration.md 为本轮代码检查，sample.json 与 phoenix-spans.json 为私人样本。它们仅在当前环境可用，不随 Git 分发。私人材料、标注和实施进度不进入公开设计。
