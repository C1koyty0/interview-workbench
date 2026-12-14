# 语音接口契约与 AI 面试官演进方向

## 范围与当前状态

本次仅定义供应商无关的接口、类型和适配器协议，不接供应商、不识别或生成音频、不新增 UI、数据库及面试流程。所有有效 HTTP 请求返回 501；两个 WebSocket 接受连接后返回 provider_not_implemented 错误并以 1011 关闭，不返回 ready 或伪造成功结果。无效 HTTP 请求按 FastAPI 校验返回 422。WebSocket 消息的校验与状态机将在供应商接入时实现，下面是预定契约，并非当前已运行能力。

ASR 保留在线增量识别要求，约 600ms 的识别时延可作为当前可接受参考；模型块长、首文字、尾部确认及轮次结束等待分别测量。TTS 按文本输入能力区分 stream 与 segmented，与本地/云端部署无关：stream 接收增量文本并增量输出音频；segmented 接收一段已经准备好的文本，直接合成该段，不负责切分。切句由独立上游组件承担，参数不进入 TTS 请求或 Provider 协议。

## 两个接口入口

只提供 ASR `/api/speech/asr` 与 TTS `/api/speech/tts` 两个路径，不按模式新增子路径。HTTP POST 承载完整输入，WebSocket 在同一路径承载增量输入与输出；协议类型区分模式。TTS HTTP 请求通过 delivery 选择完整或流式音频输出。

## HTTP

| 方法与路径 | 输入 | 成功输出（待实现） |
| --- | --- | --- |
| POST /api/speech/asr | multipart：file 必填，language 默认 zh-CN | JSON：text、可选 language、可选 duration_ms |
| POST /api/speech/tts | JSON：text、input_mode=segmented、language、voice、output_format、sample_rate、delivery | 二进制音频；delivery=complete 完整返回，stream 逐块返回 |

HTTP 对应 segmented 模式，input_mode 可省略，默认 segmented；每个请求只合成传入的一段文本，不执行标点切分、定时攒句或多段编排。text 去除首尾空白后为 1–10000 字符；voice 为可选不透明供应商音色标识，不约定通用音色 ID。output_format 为 pcm_s16le（默认）、wav、mp3；sample_rate 为 8000 / 16000 / 24000（默认）/ 48000。delivery 默认 stream。请求字段不支持时，未来适配器应显式拒绝，不静默改为另一格式。

TTS 成功 Content-Type 对应 audio/pcm、audio/wav、audio/mpeg。PCM 为小端、有符号 16 位、单声道；客户端根据请求采样率播放。WAV/MP3 必须是一个连续可解码的音频流，不能简单拼接多个完整文件。HTTP 流式输出只代表音频输出流式；增量文本输入必须使用 WebSocket。完整输出与流式输出应使用同一个供应商音频迭代器，前者收集结果，后者透传；当前没有实现任何一种。

HTTP 流在首字节发送前完成可执行的参数及供应商检查；开始发送后若供应商失败，终止流并记录错误，不把 JSON 错误插入二进制音频。客户端不得把异常截断当作成功。完整音频上传的大小、时长及格式上限将在接入供应商时明确，当前占位接口不读取或保存音频内容，但 multipart 解析仍由框架完成。

## WebSocket

- ASR：/api/speech/asr
- TTS：/api/speech/tts
- 控制与事件用 JSON 文本帧；音频用二进制帧。一个连接对应一个请求会话。
- 客户端先发送一次 start，服务端 ready 后才能发送数据；发送与接收必须并发执行，不能等 finish 才读取输出。
- 当前占位服务直接返回 error，不等待 start。下述消息仅用于未来真实实现。

ASR start：

```json
{"type":"start","language":"zh-CN","audio":{"encoding":"pcm_s16le","sample_rate":16000,"channels":1}}
```

TTS start（stream 模式）：

```json
{"type":"start","language":"zh-CN","voice":null,"input_mode":"stream","audio":{"encoding":"pcm_s16le","sample_rate":24000,"channels":1}}
```

WebSocket 对应 stream 模式，input_mode 可省略，默认 stream；ready 携带 tts_input_mode=stream。text 帧是同一模型会话的文本增量，不代表已切好的独立句子。模型不支持增量文本输入时应返回 invalid_request，不能在 TTS 内部切句来模拟 stream。当前占位端点仍直接报未实现错误，不进行模式协商。

segmented 通过 HTTP POST 接收一段完整文本；delivery=stream 表示该段音频逐块输出，仍然是 segmented 文本输入。交付方式与文本输入模式是不同维度。HTTP 不接受 input_mode=stream，WebSocket start 不接受 input_mode=segmented；无需新增 URL 或自动模式。

### 独立切句与播报编排边界（待实现）

```text
LLM 增量文本 → 独立切句组件 → 已完成的文本段 → TTS segmented → 音频
LLM 增量文本 ───────────────────────────→ TTS stream → 音频
```

切句组件负责标点、短语边界、最长等待、文本长度和尾句提交，输出文本段而不依赖 TTS 供应商。max_chars/max_wait_ms 等策略只属于该组件，不出现在 TTS 契约中。调用方可把已经准备好的任意一段文本直接交给 segmented，无需经过切句组件。

播报编排层负责按序提交文本段、有界任务队列、播放预取、整轮完成和取消；不把这些职责放进单段 TTS Provider。下一段可以在上一段播放时合成，单段完成不代表整轮播报结束。取消时清空排队文本与播放缓冲；底层单段推理不能中断时丢弃迟到结果。音频应转换为请求确认的格式，不能拼接多个 WAV 文件头冒充连续音频。

双向会话统一使用原始 PCM，避免输入容器及输出分片解码歧义；ASR 默认 16kHz，TTS 默认 24kHz。其他允许采样率同 HTTP，供应商不支持时应明确报错。

| 方向 | 消息 | 语义 |
| --- | --- | --- |
| 服务端 → 客户端 | ready，携带 session_id、audio，TTS 另含 tts_input_mode | 供应商就绪，确认音频格式 |
| ASR 客户端 → 服务端 | 二进制 PCM | 持续输入音频；建议每包 20–100ms，未来实现需校验大小、对齐及速率 |
| ASR 服务端 → 客户端 | transcript，携带 segment_id、text、is_final | 同一 segment_id 的临时结果可覆盖；is_final=true 后该片段不可修订，不表示整个会话结束 |
| TTS 客户端 → 服务端 | text，携带 text 字符串 | 追加原样文本，单片 1–10000 字符，保留空格及标点；允许 token 或短片段粒度 |
| TTS 客户端 → 服务端 | flush | 仅 stream：请求模型输出已缓冲内容，保持输入开启；不切句、不表示合成完成 |
| TTS 服务端 → 客户端 | 二进制 PCM | 连续音频字节，收到即可排队播放 |
| 客户端 → 服务端 | finish | 结束输入，继续读取剩余结果；ASR 不接受 flush |
| 服务端 → 客户端 | completed | 全部结果发送完成，随后正常关闭（1000） |
| 客户端 → 服务端 | cancel | 取消请求，停止供应商生成；客户端同时丢弃未播放缓冲 |
| 服务端 → 客户端 | cancelled | 取消完成，随后正常关闭（1000） |
| 服务端 → 客户端 | error，携带 code、message、retryable | 终止会话；参数/状态错误用 1008，供应商错误用 1011 |

finish 后禁止追加输入；重复 start、未知字段及非法状态应被拒绝。断连必须取消供应商工作并释放资源。取消是终止当前会话，下一轮建立新连接；需要供应商内部复用连接时由适配器管理。flush 不保证音频立即返回，也不承诺任何固定 TTFA。

统一错误示例：

```json
{"type":"error","code":"provider_not_implemented","message":"语音供应商尚未实现","retryable":false}
```

错误码预留 provider_not_implemented、invalid_request、invalid_state、limit_exceeded、provider_error。错误不得包含密钥、原始供应商响应或音频内容。WebSocket 不进入 OpenAPI，请以本文及 backend/speech/contracts.py 中的类型为契约依据。

## 代码组织

```text
backend/speech/
  __init__.py        # 汇总 ASR / TTS 路由
  contracts.py       # 请求、响应与 WebSocket 消息类型
  providers.py       # AsrProvider / TtsProvider 及会话协议
  unavailable.py     # 未实现状态的统一响应
  asr/
    __init__.py      # 汇总 ASR 传输实现
    http.py         # 整段音频输入、完整文本输出
    ws.py           # 真流式音频输入、增量文本输出
  tts/
    __init__.py      # 汇总 TTS 传输实现
    http.py         # 完整文本输入，完整或流式音频输出
    ws.py           # 增量文本输入、流式音频输出
```

先按 ASR / TTS 两类能力划分，再分别拆分 HTTP / WebSocket 传输实现；对外仍为两个路径。

## 供应商适配边界

backend/speech/providers.py 按两类接口定义 AsrProvider 与 TtsProvider。AsrProvider 提供完整音频转写与打开 ASR 会话；TtsProvider 提供音频生成迭代器与打开 TTS 会话。AsrStream / TtsStream 定义增量输入、输出迭代器、finish / cancel / aclose 等方法；这里只声明 Protocol，不注册具体实现。TtsProvider.synthesize 直接合成 SynthesisRequest 中的一段文本（segmented）；open_stream 返回模型增量输入/输出会话（stream），不支持该能力时明确拒绝。Provider 不承担切句；独立切句组件及上游播报编排通过 synthesize 组合本地轻量模型。ASR 仍需在线模型。

供应商选定后再实现：格式能力校验、超时、限流、有界缓冲与背压、WebSocket Origin 校验、断连清理、取消、错误映射、供应商凭据配置及首包/最终结果时延指标。就绪事件只能在供应商真正就绪后发送。开放真实音频收发前必须完成这些约束及并发收发测试。

## AI 面试官后续方向

接入主线已有的独立面试会话层：简历与题库选题 → TTS 提问 → ASR 收集作答 → LLM 追问与点评 → TTS 回复。语音传输层只负责语音能力，不直接生成面试题或写入评分。

会话层后续负责轮次、VAD/端点判断、候选人打断、追问策略、作答持久化及评分。ASR 临时文字用于字幕，最终片段与用户轮次结束分开处理，不能把每个 is_final 都视为用户说完。打断时取消当前 TTS 并清空播放缓冲，避免旧回复混入下一轮。

验收以用户说完到开始播放回复的 P50 / P95 为主，同时拆分 ASR 句尾等待、LLM 首文本、TTS 攒句与首音频、播放缓冲。供应商价格和候选见 [语音服务调研](research/streaming-speech.md)。
