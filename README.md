# Interview Workbench（面试工作台）

围绕简历准备、面试和复盘的本地工作台。上传简历后，系统生成深挖分析与优化建议，准备内部面试计划，进行限时文字面试，并保存对话、主问题点评及维度评价。

项目使用 Python/FastAPI、SQLite、Vue 3 和 Phoenix。入口包括“简历分析”“模拟面试”“设置”，默认打开模拟面试。

- 仓库：[C1koyty0/interview-workbench](https://github.com/C1koyty0/interview-workbench)。
- 界面：[桌面](docs/screenshots/interview-focused-desktop.png)、[手机](docs/screenshots/interview-focused-mobile-390.png)。
- 设计：[项目职责](docs/design.md)、[模拟面试架构](docs/ai-interview-design.md)、[面试 Agent](docs/interview-agent/README.md)。

## 首次安装与启动

需要 Python 3.12+、Node 22+、Docker 与 Docker Compose。首次构建镜像需要联网安装依赖。先启动 Docker Desktop 或本机 Docker 服务。

在仓库根目录执行：

```sh
python3 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
(cd frontend && npm ci)
```

默认模型服务为 DeepSeek（`https://api.deepseek.com`，模型 `deepseek-flash`）。没有 `.env` 和业务设置时，Phoenix 也能使用这组默认元信息完成初始化，不需要先打开设置页。

随后启动：

```sh
./start.sh
```

启动器先等待 Phoenix 健康，再运行 Compose 的一次性 `prompt-init` 服务。初始化与契约校验成功后启动 FastAPI 和 Vite；初始化失败会停止启动并显示原因；没有模型配置本身不会阻止默认初始化。

- 前端：`http://localhost:5173`
- 后端健康检查：`http://localhost:8000/api/health`
- Phoenix：`http://localhost:6006`

打开设置页，保存并测试模型连接，然后上传简历并等待深挖分析完成。面试页依次点击“准备开始面试”和“正式进入面试”，后者才开始计时。

按 Ctrl+C 停止前后端；Phoenix 容器继续运行，便于查看追踪。后端日志轮转保存在 `data/interview-workbench.log`。前端开发日志临时保存，前端异常退出时会打印诊断。默认端口为 8000、5173、6006，启动前确保没有其他程序占用。

## Phoenix 部署与提示词初始化

仓库的 `backend/prompts/templates/published.json` 保存完整的引导发布模板。新机器不需要复制已有 Phoenix 数据卷、私人样本或本地数据库。

Compose 包含两个服务：

| 服务 | 职责 |
| --- | --- |
| `phoenix` | 保存提示词版本、发布标签及追踪数据，提供本地界面和接口 |
| `prompt-init` | 在 Phoenix 健康后创建并发布缺失模板，回读校验全部模板的 production 契约，然后退出 |

初始化不调用模型、不读取业务 SQLite、不接收模型密钥。Phoenix 版本本身要求模型元信息，默认登记 DeepSeek 的 `deepseek-flash`，无需先保存应用配置；实际面试调用仍使用应用设置中的端点、模型和凭据。默认登记只创建模板，不验证模型可用性，也不调用模型。

如需调整部署默认值，可复制 `.env.example` 为 `.env`，修改服务地址与模型名称。官方 OpenAI、DeepSeek 地址可自动识别 Phoenix 模型提供商。自定义兼容端点需要在 `.env` 中明确元信息提供商，例如：

```dotenv
INTERVIEW_WORKBENCH_PROMPT_MODEL_PROVIDER=OPENAI
```

这只描述 Phoenix 版本的模型提供商，不改变应用调用地址。当前支持 `OPENAI` 和 `DEEPSEEK`。

可以独立运行 Compose：

```sh
# 启动 Phoenix 和一次性初始化服务；首次执行会构建初始化镜像。
docker compose -f deploy/compose.phoenix.yml up -d --build
# 等待一次性初始化结束。
docker compose -f deploy/compose.phoenix.yml wait prompt-init
# 确认 prompt-init 的容器状态为 Exited (0)，再查看诊断。
docker compose -f deploy/compose.phoenix.yml ps -a prompt-init
# 查看初始化诊断。
docker compose -f deploy/compose.phoenix.yml logs prompt-init
```

已有 Phoenix 运行时，可以重新执行初始化及校验：

```sh
docker compose -f deploy/compose.phoenix.yml run --build --rm prompt-init
```

初始化可重复执行：已存在的提示词与 production 标签保持不变，新版本不会覆盖已发布内容。已有提示词缺少 production 标签、契约错误或鉴权失败时明确报错，需要核实后显式发布；初始化不会猜测应发布哪个已有版本。部分初始化失败后，已经成功创建的模板保留。

升级时新增模板会自动补齐；相同名称的模板内容发生变化时，仍需走显式版本发布流程。编辑仓库文件不等于更新 Phoenix production，反之亦然。

其他运维命令：

```sh
docker compose -f deploy/compose.phoenix.yml logs --tail 100 phoenix
docker compose -f deploy/compose.phoenix.yml stop
```

数据卷保存跨重启的 Phoenix 数据。普通重启或初始化不会删除数据；删除数据卷会丢失提示词历史及追踪，请按实际需要备份。

## 提示词管理与故障行为

所有模型工作流通过统一提示词接口加载版本，变量、角色和消息结构由应用校验。运行任务按边界冻结提示词和输入；发布标签变化只影响之后的新任务，已冻结的会话及失败步骤重试继续使用原快照。

| 情况 | 行为 |
| --- | --- |
| Phoenix 正常，production 完整 | 使用远端发布版本并保存有效缓存 |
| 网络、429 或服务端故障 | 使用有效缓存；默认 production 无缓存时使用仓库内置发布模板 |
| 缺少模板或标签、鉴权失败、契约不合法 | 明确失败，不用内置模板掩盖错误 |
| 请求明确的不可变版本 | 只能回退到该版本的有效缓存 |

`INTERVIEW_WORKBENCH_PHOENIX_ENABLED=false` 关闭追踪和启动器中的 Compose 步骤，**不改变提示词供应器**。它不是独立的“纯内置模板模式”；离线回退仍遵循上表。

本机 CLI 也提供与容器一致的部署初始化：

```sh
.venv/bin/python -m backend.prompts.registry bootstrap
```

低层 `initialize --publish-new` 保留为手动操作：使用应用已保存的模型配置，仅初始化缺失条目，不做完整部署校验。若要补发已有版本或发布候选，先核对版本内容，再执行：

```sh
.venv/bin/python -m backend.prompts.registry publish --name interview-agent-tools-turn --version VERSION_ID
mkdir -p local/prompt-iterations
.venv/bin/python -m backend.prompts.registry export --name interview-agent-tools-turn --version VERSION_ID --output local/prompt-iterations/released-template.json
```

候选版本必须保留 `metadata.interview_workbench` 中的名称、提示词标识、消息槽位和变量契约，以及 MUSTACHE 聊天模板结构。只支持简单的 `{{variable}}` 替换，不支持条件、循环和递归渲染。已有模板内容更新不会由初始化自动发布。

应用设置变更也不会自动改写 Phoenix 模型字段。需要同步其版本元信息时，可在核实模型提供商后执行：

```sh
.venv/bin/python -m backend.prompts.registry sync-model
```

该操作保留当前 production 的模板内容，显式生成并发布模型元信息更新版本，保留旧版本。当前手动模型同步识别官方 OpenAI/DeepSeek 地址。Phoenix 的交互试验界面可能需要单独配置服务商凭据，应用不会把密钥写入提示词版本。

更多契约见 [提示词设计](docs/prompts/supplier-design.md)。

## 简历、计划与面试流程

简历支持 PDF、Markdown、HTML，单文件最大 10MB，提取文本上限 60,000 字符。文本在本地提取，HTML 脚本和样式被移除；扫描 PDF 需先自行 OCR。Markdown 和 HTML 使用 UTF-8。

处理后的文本按哈希去重：相同内容复用已有记录，变化内容创建新版本。分析时，文本会发送到设置页配置的模型服务。深挖和优化建议并行执行，分别保留结果；其中一路失败时重试只补缺失结果。优化建议只评价文本内容，空建议列表也是有效结果。

“重新评价”使用最新提示词覆盖同一简历记录的分析；“重试”保留成功分支和冻结版本。已有面试计划及活动面试不随重新评价改写。

有效深挖完成即可生成内部计划，不必等待优化建议。计划按“维度与主问题 → 评分标准”分步生成，通过校验后由服务端分配内部 ID；基础题可以没有项目来源。第二步失败保留第一步，局部重试不重复生成成功步骤。历史有效计划可复用，“重新生成计划”创建独立记录。

计划问题及评分标准不向候选人公开。常规面试 30–60 分钟，60 分钟后的模型请求提示收尾，90 分钟由服务端独立结束。准备阶段不计时；用户可随时主动结束。回答失败后保留原回答，重试不增加轮次。

活动对话保存在进程内，结束后持久化。页面内导航保留会话，刷新或关闭后不支持继续本场；后端仍运行时计时继续。后端重启会结束未完成会话，无法恢复的对话不伪造成完整记录。上下文超过 180,000 字符时明确失败，不静默截断；该字符限制不等同于供应商的 token 窗口保证。

结束后将主问题及其追问、回答归组，先完成实质作答资格判断和主问题评审，再汇总维度与整场评价。总分由服务端按有效维度分计算；未考察维度不评分。开场计一轮，每个正式接收的回答再计一轮，不足三轮正常跳过点评。部分失败保留成功结果，重试只补未完成部分；重启中断的点评需手动重试。

流程与接口见 [计划设计](docs/ai-interview/plan.md)、[会话设计](docs/ai-interview/session.md)、[点评设计](docs/ai-interview/review.md)；真实模型质量、延迟与成本仍需独立测评。

## 配置与数据

配置使用 `INTERVIEW_WORKBENCH_` 前缀，可由 `.env` 或环境变量提供。模型调用参数也可通过本地设置页保存。

| 配置 | 默认值或说明 |
| --- | --- |
| `INTERVIEW_WORKBENCH_OPENAI_BASE_URL` | 默认 `https://api.deepseek.com` |
| `INTERVIEW_WORKBENCH_OPENAI_MODEL` | 默认 `deepseek-flash` |
| `INTERVIEW_WORKBENCH_OPENAI_API_KEY` | 留在本机，或由设置页保存 |
| `INTERVIEW_WORKBENCH_PHOENIX_REGISTRY_URL` | 本机 CLI 默认 `http://localhost:6006`；容器自动使用服务名地址 |
| `INTERVIEW_WORKBENCH_PHOENIX_REGISTRY_KEY` | 非本地部署需要鉴权时配置，保持本地私有 |
| `INTERVIEW_WORKBENCH_PROMPT_TAG` | 默认 `production` |
| `INTERVIEW_WORKBENCH_PROMPT_TIMEOUT` | 提示词读取超时，默认 2 秒 |
| `INTERVIEW_WORKBENCH_PHOENIX_ENABLED` | 默认开启追踪及启动器 Compose 步骤 |
| `INTERVIEW_WORKBENCH_PHOENIX_ENDPOINT` | 默认 `http://localhost:6006/v1/traces` |
| `INTERVIEW_WORKBENCH_INTERVIEW_PLAN_OUTPUT_MODE` | 默认 `json_object`；显式使用 `json_schema` 前需确认服务商支持 |

业务数据库为 `data/interviews.db`，凭据由设置页写入本地 `data/model-credential.json`，权限为 0600，API 不回显密钥。SQLite 自动升级 schema，保留已有简历、计划及面试记录。

追踪默认写入 Phoenix 的 `interview-workbench` 项目，含模型输入输出、耗时、用量和版本关联。日志、对话、追踪和失败样本均可能含私人内容，不能提交。`local/` 统一保存本地计划、测评、提示词迭代和 Git 恢复材料。

## 开发与验证

分开启动时，在仓库根目录运行后端，在 `frontend/` 运行 Vite：

```sh
.venv/bin/uvicorn backend.api:app --host localhost --port 8000
# 另一个终端：
cd frontend && npm run dev
```

安装测试依赖后执行验证：

```sh
.venv/bin/python -m pip install 'pytest>=8,<10'
.venv/bin/python -m pytest -q
(cd frontend && npm run build)
git diff --check
```

自动测试使用合成数据、临时数据库和模拟模型，不依赖个人账户或真实凭据。面试质量测评可使用仓库内的 [测评 Skill](.agents/skills/interview-evaluation/SKILL.md)，私人样本和运行结果仍放在忽略目录。

## 自主选材（可选）

默认使用原有两步规划。在仓库根目录运行 `.venv/bin/python -m backend.knowledge "/path/to/pdfs"` 提取原始材料。按[知识库说明](docs/knowledge.md)单独执行 LLM 整理与疑点复核，未处理条目不参与规划。确认允许发送资料后，在后端环境或 `.env` 中设置以下两项，重启后端后生成新计划。

```dotenv
INTERVIEW_WORKBENCH_PLANNER_AGENT_ENABLED=true
INTERVIEW_WORKBENCH_KNOWLEDGE_DB=local/knowledge.db
```

可省略第二项，仅使用个人档案。开启后，当前本地用户跨简历的能力摘要、按需读取的点评要点和资料正文会进入模型请求及可能启用的追踪。容器运行时应将知识库挂载到容器内并指定对应路径。历史事实、提问和评分仍以各自场次的证据为准。关闭开关后新规划沿用原流程，已创建任务的重试仍按冻结的输入执行。

详见[知识库](docs/knowledge.md)、[能力档案](docs/profile.md)和[规划工具与重试](docs/planner-agent.md)。
