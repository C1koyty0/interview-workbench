# 个人中文实时对话 TTS / ASR 选型调研

调研日期：2026-11-05。状态：官方资料调研完成，付费 API 与实际网络延迟尚未实测。本文记录候选与验证方法，不代表已接入或已完成性能验收。

## 需求与结论

- 中文实时语音对话，兼顾英文，个人小用量。
- ASR 必须持续接收麦克风音频，并在音频输入结束前增量返回文字。
- TTS 必须支持增量文本输入与流式音频输出，可直接接收 LLM 的增量文本，无需等待完整回复。
- 音色要求较低，以清晰可懂为门槛，优先考虑实际时延和价格。

优先验证三组：

| 方案 | ASR | TTS | 选择理由 |
| --- | --- | --- | --- |
| A：默认低成本基线 | 阿里 Paraformer Realtime v2 | 腾讯精品音色，流式文本语音合成接口 | 已核实候选中，个人按量成本最低的组合 |
| B：单平台对照 | 腾讯实时 ASR 大模型 2.0 | 腾讯精品音色，流式文本语音合成接口 | 与 A 成本接近，比较 ASR 识别及句尾等待时间 |
| C：TTS 延迟对照 | 阿里 Paraformer Realtime v2 | 阿里 CosyVoice v3.5 Flash | 支持增量文本及 flush，比较主动触发合成后的首音频速度 |

当前能够确定 A 的价格优势，尚不能确定哪组实际最快。以端到端延迟测试结果决定最终默认配置。

## 计价与时延口径

价格采用公开小用量按量价，保留原币种，不使用大额资源包折扣。阿里云采用北京地域，腾讯采用国内标准价；其他地域或跨境服务需重新核价。免费额度、试用活动与长期付费预算分开计算。

TTS 统一换算为每万汉字：腾讯一个汉字计一个字符，阿里和 MiniMax 本文涉及的字符计费模型一个汉字计两个字符；Fish 与硅基流动按 UTF-8 字节计费，常见汉字按三字节估算。标点、英文和特殊字符按厂商规则另计。

- TTS 首音频延迟（TTFA）：从发送第一个增量文本片段，到接收到第一段可播放音频；包含服务端攒句等待。另记录首个完整句子或 flush 发出到首音频的耗时，帮助定位瓶颈。
- ASR 首结果延迟：从开始发送语音，到返回第一段临时文字；临时文字可能修订。
- ASR 最终结果延迟：从用户说完，到得到可供后续处理的最终文字；需区分提前结束事件与正式提交。
- 端到端回复延迟：从用户说完，到客户端开始播放 AI 回复，包含 ASR、断句、LLM、TTS、网络及播放缓冲。

流式接口仍可能为了语音连贯性攒句。不能把模型宣传 TTFA、ASR 发包间隔或一次提交完整句子的测试结果，当作真实增量输入场景的端到端延迟。

## TTS 真流式候选

| 服务 | 官方按量价 | 每万汉字成本 | 接口及延迟结论 |
| --- | --- | --- | --- |
| 腾讯精品音色 | ¥0.3 / 万字符 | ¥0.30 | stream_wsv2 支持持续逐字文本输入、二进制音频输出；文档列出精品音色支持。未找到可比较的官方 TTFA |
| 腾讯大模型音色 | 小用量 ¥1.2 / 万字符 | ¥1.20 | 同一流式文本接口；需与精品、超自然音色的价格区分 |
| 阿里 CosyVoice v3.5 Flash | ¥0.8 / 万计费字符 | ¥1.60 | 支持分段文本输入、逐段音频输出及 flush；未找到可比较的 TTFA |
| 阿里 Qwen3-TTS-Flash-Realtime | ¥1 / 万计费字符 | ¥2.00 | 支持增量文本及音频输出；需测试会话模式与提交策略 |
| Fish S2.1 Pro | $15 / 百万 UTF-8 字节 | 约 $0.45 | WebSocket 支持增量文本输入；官方标准 API 宣传约 90ms TTFA，非本项目实测，也不直接代表增量输入端到端延迟 |
| MiniMax speech-2.8-turbo | ¥2 / 万计费字符 | ¥4.00 | t2a_v2_bidi 支持逐字输入、分块音频返回、task_flush 和 task_cancel；未找到可比较的完整 TTFA |

腾讯必须使用[流式文本语音合成接口](https://cloud.tencent.com/document/product/1073/108595)，地址为 `wss://tts.cloud.tencent.com/stream_wsv2`。只接受完整文本再返回音频流的“实时语音合成”接口不能替代本需求。

腾讯服务端按句子标点切分，文档列出全角 `。；？！`、半角 `;?!` 和换行符；缺少合适标点可能长时间缓存。需要测试短首句及迟迟没有句末标点两种情况。该接口默认精品和大模型音色各支持 20 路并发，个人单路应用通常不需增购并发。

阿里实时合成文档列出 `cosyvoice-v3.5-flash`，支持分段发送文本、接收音频，并通过 flush 触发缓冲文本合成。

MiniMax 要使用专用双向接口 `/ws/v1/t2a_v2_bidi`。普通 `/ws/v1/t2a_v2` 由客户端负责攒句，不能直接照搬逐 token 输入。双向接口仍会自动攒句；短尾句无标点时应使用 task_flush。quality 文本归一化还会额外增加预处理延迟，低延迟测试先采用 basic。

Fish 的 `s2.1-pro-free` 当前免费窗口截至 2026-11-30，受公平使用规则约束，无 TTFA / 可用性保证，请求可能用于改进模型。可作为试验候选，不作为永久免费预算依据。付费 API 无订阅费或月最低消费；最低充值额本次未核实。

腾讯精品音色一次性免费资源包为 800 万字符、领取后三个月有效；大模型音色为 10 万字符。长期成本仍使用按量价。MiniMax 最小 Turbo 包 ¥360 / 200 万计费字符，仅一个月有效，对本文个人用量不划算；最低按量充值额本次未核实。

## ASR 真流式候选

| 服务 | 小用量价格 | 流式能力与延迟结论 |
| --- | --- | --- |
| 阿里 Paraformer Realtime v2 | ¥0.864 / 小时 | 持续音频输入、增量结果；北京地域每月 10 小时免费额度。首结果及最终结果延迟待测 |
| 腾讯实时 ASR 大模型 2.0 | ¥1 / 小时 | WebSocket 持续音频输入、增量结果。文档建议每 200ms 发包，该值不是识别延迟；大模型 2.0 不享有传统实时 ASR 的每月 5 小时免费额度 |
| 豆包流式 ASR 2.0 | ¥1 / 小时 | 实时流式识别候选；具体接入行为和实际延迟待验 |
| 阿里 Fun-ASR / Qwen3-ASR Realtime | ¥1.188 / 小时 | 持续音频输入、增量结果；中文、中英混说及句尾延迟对照 |
| Fish transcribe-stream-1（Preview） | $0.36 / 会话小时 | WebSocket 真流式；按连接会话时长计费，静音连接也累计费用 |

Fish 官方文档披露生产服务使用合成语音测得：首个 draft 在开口后约 500ms，eager_end_of_turn 在停声后约 600ms，committed 在停声后约 1,100ms。网络和音频发送方式另增加耗时。若等 committed 后才调用 LLM，ASR 一环就可能先占约 1.1 秒；提前事件需处理被后续语音推翻的情况。

以下不进入当前短名单：

- MiniMax asr-1.0：文件输入、可流式输出文字；文档明确不支持音频流式输入。
- 硅基 SenseVoiceSmall：本次核实的公开接口为文件上传转写，未确认持续音频输入。
- 硅基 CosyVoice2 TTS：确认音频流式输出，但本次未确认增量文本输入接口。

“未确认”不代表厂商绝对不提供该能力；取得明确接口资料后再复评。

## 个人月成本估算

假设每月 30 小时实际发送的 ASR 音频、18 万汉字 TTS 输出；约对应每日一小时会话、AI 说话占一半、每分钟 200 汉字。音频发送和计费策略会影响 ASR 实际费用。下表不含文本 LLM、标点、税费和一次性试用资源。

| 方案 | ASR | TTS | 合计 | 计入 Paraformer 每月 10 小时免费额度后 |
| --- | --- | --- | --- | --- |
| A：Paraformer + 腾讯精品 | ¥25.92 | ¥5.40 | ¥31.32 | ¥22.68 |
| B：腾讯 ASR 2.0 + 腾讯精品 | ¥30.00 | ¥5.40 | ¥35.40 | 不适用 |
| C：Paraformer + CosyVoice v3.5 Flash | ¥25.92 | ¥28.80 | ¥54.72 | ¥46.08 |

## 后续验证

- [ ] 用 A、B、C 相同语料和网络环境测试，记录 P50 / P95、失败率和计费用量。
- [ ] 分别统计首次连接与连接复用；输出实际部署地域、音频格式及采样率。
- [ ] TTS 模拟 LLM 增量输出，覆盖短首句、迟到句号、无句末标点尾句及 flush；并发接收和播放音频，不等整段响应完成。
- [ ] ASR 覆盖中英文混说、数字、人名、停顿和中途改口；分别测首个临时结果、提前轮次结束和最终结果。
- [ ] 记录用户说完到开始播放回复的端到端延迟，避免只测单模型首包。
- [ ] 测试用户打断时取消生成、清空播放缓冲及下一轮恢复；确认取消后的实际计费。
- [ ] 开通时重新确认价格、免费额度、后付费开关和具体模型可用性。腾讯计费页对后付费默认开关存在前后描述不一致，以控制台实际状态为准。

## 官方来源

1. [腾讯 TTS 价格与免费额度](https://cloud.tencent.com/document/product/1073/34112)
2. [腾讯流式文本语音合成](https://cloud.tencent.com/document/product/1073/108595)
3. [腾讯音色列表](https://cloud.tencent.com/document/product/1073/92668)
4. [腾讯 ASR 价格与免费额度](https://cloud.tencent.com/document/product/1093/35686)
5. [腾讯实时 ASR V2](https://cloud.tencent.com/document/product/1093/131127)
6. [阿里云模型价格](https://help.aliyun.com/zh/model-studio/model-pricing)
7. [阿里云实时语音合成](https://help.aliyun.com/zh/model-studio/qwen-tts-realtime)
8. [豆包语音计费](https://www.volcengine.com/docs/6561/1359370)
9. [MiniMax 定价](https://platform.minimaxi.com/docs/guides/pricing-paygo)
10. [MiniMax 双向流式 TTS](https://platform.minimaxi.com/docs/api-reference/speech-t2a-websocket-bidi)
11. [MiniMax 同步 TTS 与归一化](https://platform.minimaxi.com/docs/guides/speech-t2a-websocket)
12. [MiniMax ASR 能力与限制](https://platform.minimaxi.com/docs/guides/speech-to-text)
13. [Fish API 定价与限流](https://docs.fish.audio/developer-guide/models-pricing/pricing-and-rate-limits)
14. [Fish TTS 流式接口](https://docs.fish.audio/features/realtime-streaming)
15. [Fish 实时 ASR 及延迟](https://docs.fish.audio/features/speech-to-text/realtime)
16. [Fish 免费模型、延迟及有效期公告](https://fish.audio/blog/s2-1-pro-free-api/)
17. [硅基流动价格](https://siliconflow.cn/pricing)
18. [硅基流动 TTS 文档](https://docs.siliconflow.cn/docs/userguide/capabilities/text-to-speech)
19. [硅基流动 ASR 接口](https://docs.siliconflow.cn/docs/api/audio-transcriptions-post)
