# 本地 ASR / TTS 低时延方案调研

调研日期：2026-11-29；需求确认更新：2026-11-30。状态：已核对项目官方仓库、模型卡及部分推理代码，未安装模型、未执行本机推理；所有本机时延仍待实测。补充 [云端语音服务调研](streaming-speech.md)，按用户确认更新流式与单段合成的职责边界。

## 需求与硬件假设

- 中文面试对话，兼顾英文术语；允许音色与识别效果适度下降，优先交互时延。
- 以 Apple Silicon Mac、单人单路为部署假设；具体芯片、内存及其他硬件需独立实测。
- 本文的“全本地”指 ASR、TTS、VAD、文本前处理及播放在本机运行；面试 LLM 是否本地化是独立选择。首次下载模型/依赖后，应在断网环境验收运行期不依赖外部服务。
- 评估下述小模型组合时分别记录内存占用和实时性能；GPU/CPU 算力、内存带宽及并发负载共同决定持续生成速度。

## 结论

1. 本地 ASR 有成熟的中文真流式方案，优先试验 sherpa-onnx 的中英 streaming Zipformer，使用 CPU 推理；对照 FunASR 的 Paraformer-zh-streaming。必须选择 online/streaming 权重。
2. 用户已确认接受本地 TTS 按短句分段合成，先试 Kokoro 中文/中英模型，备选 MeloTTS；它们成为主要候选，模型原生双向流式不再是本地 TTS 的硬要求。
3. 用户已确认 ASR 约 600ms 时延勉强可接受，Paraformer streaming 的 600ms 分块可进入首轮验证；块长不等于实际识别时延，仍须分别测首文字、尾部稳定和轮次结束等待。CosyVoice 2/3 保留为原生双向流式对照。
4. Qwen3-TTS 0.6B + MLX 是 Mac 上值得测的质量对照，但已查阅的 mlx-audio 实现接受完整 text 字符串，stream 控制音频输出，不足以证明可在同一会话中追加文本。Qwen3-ASR 官方流式路径当前基于 vLLM，也不能直接视为 Mac 现成方案。
5. 目前只能确定候选与取舍，不能宣称在目标硬件上已达到某个毫秒数，或本地一定比云端快。

## ASR 候选

| 候选 | 已核实能力 | 适用性与限制 |
| --- | --- | --- |
| sherpa-onnx + 中英 streaming Zipformer | 支持 macOS、CPU、在线识别；有中文/中英流式预训练模型 | 首选低资源基线；核对具体权重的语言、块长、右上下文和许可。专业词、口音及噪声效果需测 |
| FunASR + Paraformer-zh-streaming | 官方列为 220M、中英、流式识别；示例逐块输入并保留会话 cache | 中文对照；官方示例 chunk_size=[0,10,5]，每块 600ms，不应预期逐 20ms 喂入就有逐 20ms 识别结果；CPU 路径需本机验证 |
| SenseVoiceSmall + VAD | 多语种整段/分段转写，适合 CPU/ONNX 路径 | 可作提交后校正或文件识别对照；VAD 切段再识别与持续增量识别不同，不能替代现有真流式要求 |
| Whisper / whisper.cpp / MLX Whisper | 有成熟本地推理生态；通过滚动窗口等策略可构建实时体验 | 初版低时延中文对话不优先，窗口与稳定文字确认会引入等待；框架实现实时不等于模型原生在线 |
| Qwen3-ASR 0.6B | 官方支持中文、英文等，支持流式/离线统一模型 | 官方工具的流式推理当前仅 vLLM；Mac 社区移植须分别检查实际增量输入、缓存及性能 |

ASR 有三个不同时间点：临时文字、稳定片段、用户整轮回答结束。识别器的 endpoint/is_final 不能直接触发面试官抢答。面试思考停顿比普通聊天更长，需要独立轮次策略；可提供手动“回答完毕”以绕过静音等待。

## TTS 候选

| 候选 | 已核实能力 | 项目判断 |
| --- | --- | --- |
| Kokoro 82M，经 sherpa-onnx / kokoro-onnx / MLX | 82M；有中文/中英模型与音色；ONNX CPU、Apple Silicon MLX 路径；模型权重 Apache-2.0 | 轻量首选。按短句提交生成，前一段播放时生成下一段；多音字、数字、英文混读和拼接韵律需听测 |
| MeloTTS 中文模型 | 官方明确中文夹英文与 CPU 实时推理 | 轻量备选；API 按文本调用，需要应用分句。CPU 实时宣传不代表首音频时延；中文前处理依赖需一起预热 |
| CosyVoice 2/3，0.5B 系列 | 官方声明 bi-streaming；示例提供 text_generator 输入；官方宣传最低 150ms | 需要原生双向流式时优先验证。核对具体模型版本、stream=True 组合和缓冲行为；CUDA/TensorRT/vLLM 优化不能直接套到 目标 Apple Silicon 硬件 |
| Qwen3-TTS 0.6B CustomVoice + mlx-audio | 官方中文支持、流式架构；社区 MLX 有音频流式输出 | Mac 质量对照。查阅实现的 generate_custom_voice(text: str, stream=False, streaming_interval=2.0)，传完整字符串；默认音频块设置也须测调，2.0 是音频分块参数，不是已测墙钟时延 |

Qwen3-TTS 官方的“最低 97ms”和 CosyVoice 的“最低 150ms”属于其公布配置下的宣传/测量，不是本项目测量值。MLX 是 Apple Silicon 执行框架及社区移植路径，不是某个模型对中文、增量输入或低延迟的保证。

## 流式要求与应用分句的取舍

2026-11-30 用户确认：ASR 约 600ms 时延可接受；本地 TTS 接受切句。ASR 仍需在线增量识别；TTS 模式命名为 stream（增量文本输入/音频输出）和 segmented（一段文本直接合成），与本地或云端部署无关。切句是独立上游组件，输出已完成文本段交给 segmented；TTS 不切句、不接收 segmentation 策略。HTTP 为 segmented，可通过 delivery=stream 分块交付该段音频；WebSocket 为 stream。删除 auto/native 模式与 TtsSegmentation，旧请求省略 input_mode 仍可解析。切句、播报编排及模型运行时尚未实现。

已确认采用应用分句作为本地轻量实现方向：

```text
麦克风 → PCM/重采样 → 在线 ASR → 临时字幕
                                  ↓ 稳定文字 + 回答结束判断
                              现有面试会话 / LLM
                                  ↓ 增量文本
                         有界文本缓冲 / 短句切分
                                  ↓
                         Kokoro 或 MeloTTS → 播放队列
```

- 不等待整段 LLM 回复。候选切分策略为句末标点优先，并测试逗号/短语边界与最长等待；8–20 个中文字符可作初始试验区间，不作为固定规则。
- 文本缓冲最长等待只控制何时提交，不能保证立即有可播音频。缩短首句会牺牲韵律；数字、英文缩写和专名不宜任意截断。
- 独立切句组件负责文本边界与等待策略，播报编排层负责多段顺序、预取和整轮取消；TTS segmented 只处理传入的一段文本，TTS stream 的 flush 只请求模型输出缓冲，不负责应用切句。
- 播放期间持续采集用于检测打断；优先戴耳机验证，外放需要回声处理，避免模型识别自己的声音。
- 取消时先清空播放队列并使旧音频失效；底层整段推理若无法即时中断，停止后续任务并丢弃其迟到结果。

## 建议验收目标（目标值，不是性能预测）

模型预加载、前处理预热、单路正常负载下先采用以下门槛，另报告冷启动和并发负载：

| 指标 | 初始目标 | 测量口径 |
| --- | --- | --- |
| ASR 首个非空临时结果 | P50 约600ms 可接受，P95 ≤1s 为初始目标 | 开始发声到客户端收到文字，包含实际音频喂入节奏 |
| ASR 尾部确认 | P95 ≤800ms | 最后一个真实语音采样到最后片段稳定，含识别端点等待；与用户轮次结束分开统计 |
| 用户轮次静音阈值 | 600–1000ms 起测 | 仅初始参数；以思考停顿误抢答率决定是否加长，不为达时延牺牲回答完整性 |
| TTS 首个可播放音频 | P50 ≤300ms，P95 ≤700ms | 从可提交短句/模型输入到首音频，另统计首个 LLM token 到首音频的缓冲等待 |
| TTS 持续生成速度 | RTF ≤0.5 为优先目标，持续 ≥1 不通过 | 推理耗时/生成音频时长；同时测长句、连续任务与播放欠载 |
| 打断停止本机播放 | P95 ≤150ms | 从打断被确认到旧音频不再播放；另外记录语音开始到检测确认的时间 |
| 完整交互 | 争取 P50 ≤1.5s、P95 ≤2.5s | 用户说完到开始播放有效回复，包含轮次判断、LLM、TTS、播放；依赖现有 LLM 首文本速度，不能由语音模型单独保证 |

不能把各组件的 P50/P95 简单相加视为整体分位数。整链路需要独立采集；未达到首临时结果目标的 600ms 分块配置应如实记录，再比较其他配置或模型。

## 实测顺序

1. 固定目标硬件、16kHz 单声道输入、单人单路，记录模型文件版本/哈希、运行时版本、线程数、量化及音频块长。
2. ASR 比较 streaming Zipformer 与 Paraformer streaming；用普通中文、中英混说、技术术语、数字、人名、改口、思考停顿和背景噪声测 CER/关键实体准确率、临时/最终结果时延及误抢答。
3. TTS 首先比较 Kokoro、MeloTTS 的单段合成，再由独立切句与播报编排组件组合；CosyVoice 作为原生双向流式对照，Qwen3-TTS MLX 作为质量对照。
4. 用相同的定时 LLM 文本片段重放测试，覆盖短首句、迟到标点、无句末标点尾句、数字跨片段和英文缩写。听测清晰度、漏读、重复、停顿与片段间韵律。
5. 每个场景至少 30 次，分别记录冷启动、预热、长时间连续运行；较稳定的 P95 需要更多样本。测单模型及 ASR/TTS 同时运行、浏览器/服务共存的负载。
6. 最后接现有面试会话，测真实 LLM 首文本和语音播放；测试打断、迟到音频、断连、队列积压及回声。ASR/TTS 首次加载后在断网条件重跑。

实施时建议用独立 Python 3.11/3.12 语音环境/进程，通过本机连接接入现有 Provider 边界，避免音频依赖影响主服务 Python 环境。Mac GPU 路径先使用 macOS 原生运行，不能默认 Linux Docker 环境能够直接使用 Metal/MLX 加速。运行时与模型权重的许可分别核对。

## 官方与实现来源

查阅的是调研当日的在线文档/主分支；正式选型时固定版本，避免滚动文档改变能力边界。

1. [sherpa-onnx：平台、在线/离线识别及语音合成](https://github.com/k2-fsa/sherpa-onnx)
2. [sherpa-onnx streaming Zipformer 模型](https://k2-fsa.github.io/sherpa/onnx/pretrained_models/online-transducer/zipformer-transducer-models.html)
3. [FunASR：Paraformer streaming 模型与分块示例](https://github.com/modelscope/FunASR/blob/main/README_zh.md)
4. [Kokoro 82M 模型卡](https://huggingface.co/hexgrad/Kokoro-82M)
5. [sherpa-onnx Kokoro 中文/中英模型](https://k2-fsa.github.io/sherpa/onnx/tts/pretrained_models/kokoro.html)
6. [kokoro-onnx：CPU、Mac、模型大小及许可](https://github.com/thewh1teagle/kokoro-onnx)
7. [MeloTTS：中英混读与 CPU 实时推理](https://github.com/myshell-ai/MeloTTS)
8. [CosyVoice：双向流式及模型说明](https://github.com/FunAudioLLM/CosyVoice)
9. [CosyVoice 文本生成器示例](https://github.com/FunAudioLLM/CosyVoice/blob/main/example.py)
10. [Qwen3-TTS：模型、流式说明与公开 API](https://github.com/QwenLM/Qwen3-TTS)
11. [mlx-audio：Apple Silicon、Kokoro 与 Qwen3-TTS](https://github.com/Blaizzy/mlx-audio)
12. [mlx-audio Qwen3-TTS 实现：text、stream、streaming_interval](https://github.com/Blaizzy/mlx-audio/blob/main/mlx_audio/tts/models/qwen3_tts/qwen3_tts.py)
13. [Qwen3-ASR：Streaming Inference 的 vLLM 边界](https://github.com/QwenLM/Qwen3-ASR#streaming-inference)
14. [faster-whisper：实时应用由额外流式策略构建](https://github.com/SYSTRAN/faster-whisper)
