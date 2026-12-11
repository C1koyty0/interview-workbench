# LLM 故障记录与 Trace 评估

更新：2026-11-13。决策：历史JSON格式与本地失败留档已修复，现按用户要求接入默认开启的Docker Phoenix。

## 已修复的问题

会话始终携带完整历史，但旧实现把assistant的JSON输出拆成text后，将纯文本作为下一次请求的assistant消息。它与系统要求的JSON格式不一致，多轮示例会降低格式遵循度。现在历史assistant内容统一序列化为text/finished对象，用户原文、角色和顺序不变；保存实际finished值，旧消息默认false。前端仍只显示自然发言，不将内部计划暴露给候选人。

此前仅有一次回答的真实样本不足以验证多轮可靠性。修复后使用当前deepseek-flash和合成回答验证开场加三轮回答，四次均通过严格解析；一次JSON模式空白经有界兼容重试成功。该样本不能保证所有供应商及长会话都成功，仍保留错误诊断和重试。

## 本地失败记录

`data/llm-failures/<artifact_id>.json` 保存请求messages/parameters、模型、响应message/usage/finish_reason、解析位置或结构校验字段，以及可用的session_id/request_id/attempt。HTTP错误和协议错误保存原始响应体；网络错误记录无响应。一次调用可能同时存在通信及业务阶段记录，stage用于区分。

失败记录包含完整简历/对话，属于本地运行数据，不纳入Git，也不由API公开。目录权限0700，文件0600；凭据从记录中替换，Authorization和端点URL不写入记录。stdout仅输出安全摘要与artifact_id，不输出正文。记录写入失败不会覆盖原本的业务错误。当前不自动清理，手动清理前应保留待排查记录；长期留存与容量策略在Trace接入时完善。

记录只覆盖失败；成功调用完整链路、耗时分解、跨任务关联和对照评估由后续Trace承担。两条近似warning可通过attempt=1/2及各自artifact_id区分首次和兼容请求。旧进程已发生的失败原文无法追溯恢复。

## 方案比较与顺序

| 方案 | 对当前项目的价值 | 成本与适用范围 |
| --- | --- | --- |
| 本地失败JSON | 立刻复现实际输入、检查空白/纯文本/坏JSON、核对重试参数 | 无外部依赖，缺少可视调用树与成功样本 |
| Phoenix | OpenTelemetry/OpenInference调用链、输入输出、评估；适合Python本地调试 | 官方提供本机运行与容器部署；优先本地服务，另行固定版本并验证兼容性 |
| Langfuse | Trace、评估及提示词管理，适合后续团队协作流程 | 当前自部署包含Web、Worker、PostgreSQL、ClickHouse、Redis/Valkey与S3/Blob存储；本机首版运维较重 |

原评估的Phoenix最小接入建议（默认开关已按后续用户要求改为开启）：显式本机collector配置；一个session作为会话关联，prepare/turn/end/review作为业务span，每次LLM请求作为generation span。HTTP成功但JSON/schema失败须标为业务错误，重试为独立子span。记录模型/提示词版本、token、耗时、finish_reason与artifact_id；传播父上下文到点评线程。httpx不能仅靠自动HTTP instrumentation表达LLM语义，需要手动埋点。导出失败不影响面试，启动不依赖collector可用，不将凭据写入trace。

不将Phoenix或Langfuse作为修复模型输出格式的前置条件；Trace能呈现格式错误，但不会自行修正错误历史。引入SDK和部署后再做线程传播、正常/失败/重试链路及关闭后无行为变化的验收。

参考来源（本轮查阅）：

- [Phoenix官方仓库：本机运行、容器部署与OpenTelemetry集成](https://github.com/Arize-ai/phoenix)
- [Phoenix Self-hosting](https://arize.com/docs/phoenix/self-hosting)（文档网页抓取触发访问验证，部署判断使用官方仓库README交叉核对）
- [Langfuse Self-hosting及部署架构](https://langfuse.com/self-hosting)

## Docker与默认启用实现（2026-11-13）

用户已确定改为默认启用，Phoenix通过Docker运行并加入start.sh。`deploy/compose.phoenix.yml`固定镜像21.0.0，单容器、工作目录/data使用命名卷持久化、6006仅绑定本机；start.sh检查Docker，执行Compose启动并等待healthz。部署初始化或健康检查失败时停止应用启动并显示诊断。Ctrl+C只停止应用，Phoenix保留运行便于检查；显式compose stop停止服务，不删除卷。

后端使用独立OpenTelemetry provider和批量OTLP HTTP导出，项目interview-workbench。LLM记录完整输入输出、生成参数、token和system内容哈希；业务span关联session，点评并行线程传播父上下文。解析失败标记业务span错误，附带本地artifact_id。重试请求分别生成LLM子span；成功HTTP本身不代表业务JSON有效。导出超时2秒、队列有界，collector不可用不影响正常业务结果。直接uvicorn启动也默认导出，可用INTERVIEW_WORKBENCH_PHOENIX_ENABLED=false关闭。

本轮自动测试验证LLM属性、父子关系、业务错误、脱敏和线程传播。Docker Compose配置检查通过；镜像拉取初始遇到Docker Hub auth.docker.io EOF，后续沙盒外重试开始成功下载。Docker daemon已配置内部代理，系统7890代理当时无监听，因此未修改代理配置。容器和入库验收结果见后续更新；没有重启用户面试进程。

## Phoenix管理提示词的收益与代价

2026-11-26 更新：用户已确定统一 PromptSupplier、默认 Phoenix、其他 supplier 按需实现。具体加载、版本冻结、缓存回退、迁移范围及 feature 提交计划见[统一 PromptSupplier 契约](../prompts/supplier-design.md)（已完成 review 并实施）。下文“先保持 Git 为运行来源”为历史阶段建议，不再作为后续目标；Trace 默认启用与 Registry 加载是独立配置。

Phoenix当前服务端提供提示词模板、版本和版本标签API。它可用于集中查看和发布模板，将候选版本在Playground/评估样本上对照，并把Trace关联到实际版本；调整提示词不必重新发布应用。对频繁调试问题推进和评分标准有直接价值。

代价是运行配置从Git扩展到外部数据库：代码review不能单独说明线上实际行为，数据库备份和版本发布也成为运行保障。启动/首次加载可能依赖Phoenix，缓存可能导致版本生效延迟；可移动标签若每轮解析会造成同一场面试更换规则。模板参数、模型参数、JSON schema仍需应用校验，Phoenix不能代替业务契约。输入包含完整简历/对话，云端托管与访问控制需要独立决定，当前只发送本机。

建议先保持Git为运行来源，积累Trace与固定评估样本，再增量接入Prompt Registry：按用途分别管理plan/turn/review模板，发布不可变版本，标签仅用于选版本；创建面试时解析一次并固定版本/内容/哈希，点评冻结自己的版本。缓存最后可用版本，Phoenix离线时回退本地模板；已开始会话不因标签移动改变规则。把版本ID写入会话和Trace后，再考虑将Phoenix设为日常发布入口。此项尚未实施，本轮不改变运行时提示词来源。

API参考：[Phoenix prompts服务端定义](https://github.com/Arize-ai/phoenix/blob/main/src/phoenix/server/api/routers/v1/prompts.py)。

## 实际部署验收结果

沙盒外使用Docker daemon现有代理成功拉取镜像，容器已Healthy，Phoenix 21.0.0的healthz/UI和REST服务正常。合成Trace已实际写入interview-workbench项目，REST读取确认父span、LLM子span、JSON校验错误span和父子ID，未使用真实账号或模型请求。验收发现OTLP导出会继承不可用的7891环境代理；现对localhost/loopback collector禁用环境代理，新增回归测试。未修改系统或Docker代理，也未重启活动面试进程。start.sh模拟验收确认默认Compose启动及Ctrl+C保留Phoenix。


## PromptSupplier 实施（2026-11-26）

[统一 PromptSupplier](../prompts/supplier-design.md)已按用户 review 契约实施。Phoenix 为默认运行模板来源，13 份发布模板经显式初始化写入本机 Registry；运行读取不会移动标签。Trace 增加稳定名称、supplier、实际不可变版本、模板哈希、加载来源和修复模板引用，动态 system 哈希独立记录。网络不可用时按选择器回退缓存/发布资源；配置或模板错误明确失败。Trace 开关不控制 supplier。配置、初始化、发布及导出命令见 [README](../../README.md#phoenix-prompt-supplier)。候选和实验历史不纳入项目 Git；质量标注仍等待后续真实样本。
