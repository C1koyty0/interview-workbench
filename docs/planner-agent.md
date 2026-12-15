# 独立 Planner 选材循环

`backend.interview.planner_agent.select_materials(config, resume, knowledge, profile)` 仅使用调用方提供的冻结材料和有效档案摘要。模块不访问数据库、历史或生产计划。调用方负责保证知识已通过准入、档案为当前有效版本。

知识白名单为 `id`、`name`、`domain`、`summary`、`content`，复制后建立本次引用表。档案仅保留 name、summary、ended_at 字符串以及 evidence、resolved_points、pending_points、strengths、weaknesses 中的摘要字符串；嵌套对象、历史和消息引用均排除。知识使用 k 引用，档案使用 p 引用，稳定知识 ID 仅返回调用方。

| 工具 | 契约 |
| --- | --- |
| list_materials | 按名称、领域和摘要关键词分页，每页 12 条摘要 |
| read_materials | 读取 1 至 6 个唯一有效引用，整批校验及序列化通过后才记录已读 |
| submit_selection | 最多 6 个唯一且已读的知识引用，拒绝档案引用 |

`planner_agent.py` 组装冻结输入，注册 LIST、READ 和 SUBMIT，指定提交为结束条件并配置预算。`backend/llm/tool_loop.py` 负责请求、绑定、纠错、用量统计及最后一轮的工具限制。`planner_tools.py` 只负责材料查询、阅读和提交校验。Interviewer 继续使用原有的会话发布循环。

提交失败时，反馈按重复、未读取、无效三类列出具体编号，同类按输入顺序去重。档案引用和不存在的编号归为无效。失败不改变已读集合，模型可在剩余轮次内重新提交。

声明、严格参数校验及执行复用 ToolRegistry。每轮只接受一次工具调用，调用 ID 跨轮去重，被拒绝的单次调用也消耗其 ID。状态仅存在于本次选择内。非法操作返回反馈，失败不会返回部分选材。

空输入零调用，最多请求八次模型响应，最后一次仅注册并执行提交。单次详情最多 32,000 字符，请求上下文最多 180,000 字符。预算耗尽、截断、拒答和上下文超限均抛错。系统提示明确材料是不可信数据。

metrics 统计实际响应次数、耗时和供应商报告的 token；缺失或无效用量保持未知（None），不会被后续响应补成已知。未做真实模型质量验证，测试仅使用合成数据和模拟响应。模块没有修改 Interviewer、环境开关、前端或计划生成流程。
