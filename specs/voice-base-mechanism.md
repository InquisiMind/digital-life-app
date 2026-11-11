# 声音模块基座化 · 协议类型与本地引擎 spec（草稿，2026-11-07）

状态：设计草稿，待 zhp 审。协议抽象未动工——语音链路刚稳（0.8s 终断），先立账本再动手。

## 产品定位（zhp 2026-11-07 拍板，三轮收敛定稿）

- **三档框架**（TTS/ASR 两卡独立选档不耦合）：
  1. **最简**（TTS 独有）：macOS 系统合成 say，0 下载即选即用；
  2. **开源版**（免费好用）：TTS=vits 中文 115MB（CPU 即时）/ ASR=SenseVoice 229MB；设置页选中档→右侧下载按钮+预计体积→完成自动配置生效；每档配样音试听（动态合成，听到的即真实效果）。
  3. **API 版**（推荐 · 极致）：豆包（TTS/ASR 共用同一应用授权，选 API 档才显示凭据字段）。
- Qwen3-TTS（700MB MLX）退为**手动配置高端位**不进默认 UI（zhp："压缩包太大用户就不想装了，整个应用就废了"）。
- 选档不下模型不搞死语音入口（会话能开，转写返回空）。
- **硬约束：避免功能损伤**——本地模式下终断、声纹、值守唤醒、播放链全部保住（见 §4 归零论证）。

## 1. LLM 侧已定的事实（对照系）

协议族 ChatProtocol（`infrastructure/ai/protocols.py`，ad86a4a）按三个正交维度切：
**鉴权头 × wire 格式 × 流事件形状**。openai 类覆盖国产全系+本地推理+聚合网关，anthropic
类覆盖 Claude；Gemini 走官方 openai 兼容层零代码；OpenAI Responses API 不跟（server-side
工具方向与我们相反）。供应商下拉内隐协议（d4df7b6）。

## 2. 语音侧协议类型盘点（业界现状 2026-11）

ASR 三形态：

| 形态 | 传输/事件形状 | 谁在用 | 我们状态 |
|---|---|---|---|
| WS 流式·句级 | `utterances[]` 带 start_time/definite | 豆包 volc_sauc | ✅ 已接 |
| WS 流式·逐字 | data/end 段协议 | 讯飞 RTASR | ✅ 已接 |
| HTTP 整段 | `/v1/audio/transcriptions` 事实标准 | OpenAI/Groq/本地系 | ❌ 未接 |

TTS 三形态：

| 形态 | 传输/事件形状 | 谁在用 | 我们状态 |
|---|---|---|---|
| WS 音频流 | 二进制帧边合成边播 | 豆包 TTS | ✅ 已接 |
| HTTP 整段音频 | `/v1/audio/speech` | OpenAI/SiliconFlow 兼容系 | ❌ 未接 |
| 进程内本地 | 进程调用出 wav/pcm | 本地引擎 | ❌ 未接 |

三正交维度：**传输形态**（WS 流式/HTTP 整段/进程内）、**事件形状**（逐字/句级 utterances/
音频帧）、**结束判据语义**（end 段/definite/last 帧）。36s 终断事故（豆包持续流不发 last 帧
definite 憋 36s）的真根因卡在第三维度——协议差异不是实现细节，是语义差异，必须抽象进接口。

## 3. 本地引擎选型（零注册 × 中文 × Mac arm64 × 功能无损）

### ASR：sherpa-onnx 一栈四用（首选，高置信）

- **sherpa-onnx + SenseVoice-small / Paraformer**：
  - 零注册零 key：pip 装 + 下 onnx 模型即用，C++/onnxruntime，进程内调用，单机版打包友好。
  - **依赖复用**：栈内已有 KWS（值守唤醒）+ Silero VAD + 声纹嵌入（ERes2NetV2）三件全是
    sherpa-onnx——ASR 加进来是四合一，不引新栈。
  - SenseVoice-small：中文带标点、带时间戳，RTF 极低（CPU 都快，M 系更快）；Paraformer 有
    流式版（zh-en bilingual zipformer）可作未来升级位。
- whisper.cpp（Metal+large-v3-turbo）：备选。多语言强但中文标点弱、静音幻觉著名、30s
  padding 短句低效。多语言硬需求出现时再上。
- FunASR 原生 Python 服务：跳过——sherpa-onnx 已能跑它的模型，不引双栈。

### TTS：Mac 上"质量×速度×中文"三角尚无一步到位答案（如实告知）

**现状先行**：本地 TTS 已在链路——Kokoro-82M server（:8300 常驻）在降级链末端
（doubao→xfs→xf→kokoro→say），二十一/二十三期实测其单调劣化病（同文本连发 0.8→3.3s）
后弃为主路径。所以本节是**升级选型**，不是从零新增。

| 候选 | 参数量 | 中文 | Mac arm64 | 判断 |
|---|---|---|---|---|
| **Qwen3-TTS 0.6B**（已拍板） | 0.6B | ✅ 实测回环逐字还原+标点 | MLX 8bit 热身后 **RTF 0.51** | **✅ 本地 TTS 默认**（zhp 2026-11-07 "qwen3呗"） |
| Qwen3-TTS 1.7B | 1.7B | ✅ 质量上限更高 | MLX 8bit 实测 RTF 1.4-2.0 慢于实时 | ❌ 本机速度不达标，未来硬件升级位 |
| Spark-TTS | 0.5B | ✅ 中英双强 | 有 MLX 移植 | 备选（Qwen3 已达标，不必再测） |
| Kokoro-82M | 82M | ⚠️ 一般 | CoreML 极快 | 已在降级链末端（现状），不进默认 |

**torch MPS 路线已弃**：qwen-tts 官方包 float32 RTF 2.27 / bf16 RTF 1.29——MPS 算子
优化不足；**MLX 才是 M 系正路**（mlx-audio 0.6.x + mlx-community 量化权重）。

## 3.5 实测记录（2026-11-07，zhp Mac 单机引擎在跑同机实测）

| 环节 | 引擎 | 数据 | 结论 |
|---|---|---|---|
| TTS 合成 | Qwen3-TTS 0.6B-8bit（MLX） | 6.6s 音频 3.34s 合成（RTF 0.51）；加载 2-5s 一次性 | ✅ 两倍实时 |
| TTS 合成 | 同上 torch MPS bf16 | RTF 1.29-1.93 | ❌ 弃 |
| TTS 合成 | Qwen3-TTS 1.7B-8bit（MLX） | RTF 1.42（含加载）/ 2.05（热身，短句固定开销占比高） | ❌ 不达标 |
| ASR 转写 | SenseVoice-small int8（sherpa-onnx CPU） | 6.6s 音频 decode 0.21s（RTF 0.03），load 0.5s | ✅ 30 倍实时 |
| 回环可懂度 | 合成→转写 | 两句逐字还原+标点还原 | ✅ |

样音交付：~/Desktop/本地语音样音/（0.6B 短/长句 + 1.7B 对照），音质主观判断待 zhp 耳听。

## 3.6 差异化落地（2026-11-07 当日）

- **模块抽离**：`infrastructure/perception/local_speech.py` 单文件——LocalQwen3TTS /
  LocalSenseVoiceASR 两类各自懒加载常驻、available() 门（依赖/模型缺失=False）、失败
  熔断（一次失败本进程不再试，防每句白试拖慢，同 voxcpm 惯例）。依赖缺失时行为与
  没有本模块完全一致——**引擎环境没装 mlx-audio 也零影响**。
- **TTS 接线**：voice_output `_synth_one` 加 `qwen3:<speaker>` 前缀路由（缺省 vivian），
  不可用/失败走既有降级链（kokoro→say）并 _notify_engine_fallback——与 doubao:/vox: 同构。
- **ASR 实时轻路径已接（2026-11-07 当日三档落地）**：web_voice provider 分支加
  `sensevoice`——LocalSenseVoiceStream 与 VolcSaucStream 接口同构（start/feed/finish），
  feed 只累积本轮 PCM（VAD 真声过门 mark_speech_start 重开缓冲防跨轮混音）；flush tick
  挂 `_maybe_local_finalize` 钩子：终断锚点静默 ≥0.9s 且缓冲 ≥1s → 整段转写 →
  **走同一 on_sentence 定稿链**（队列/声纹/分段/注入零改动）。无 partial 草稿（说完直接出
  全文蓝字）。测试：tests/test_web_voice.py -k local 3 契约（凭据缺失能开会话/钩子触发
  链路/模型缺失静默不炸）。
- 契约测试 tests/test_local_speech.py 6 例（available 门×3 + 路由降级×3）；
  test_doubao_tts + test_tts_barge_in 22 例零回归。

## 4. 功能损伤清单与归零论证（硬约束逐条过）

| 功能 | 依赖云端什么 | 本地模式状态 |
|---|---|---|
| 终断判据 v3（0.8s） | 无——声学门锚点+端点窗，纯声学（36s 修复已解耦 definite） | ✅ 原样 |
| 值守唤醒（喊名字） | 无——sherpa-onnx KWS 本来就本地 | ✅ 原样 |
| 声纹识别 | 无——音频嵌入+锚点 sim 本地算 | ✅ 原样 |
| 跨句修订重发 | 豆包 definite 链修订语义 | 退化为"一次定稿"（本地无修订），功能无损更简单 |
| 分段终态（200 字/切点） | 切点=豆包定稿边界 | 粒度变粗（整段一次转写）；可按音频时长切段补偿 |
| TTS 播放/倍速/静默期工具 | 无——消费 wav/pcm，与引擎无关 | ✅ 原样，首包延迟随引擎变化 |

结论：**无功能砍伤**；两处体验差异（修订消失、分段粒度变粗）是云端协议语义的自然退化，
产品上如实呈现。

## 5. 抽象设计：AsrProtocol / TtsProtocol（与 ChatProtocol 同构）

```
AsrProtocol:  open_stream() / feed(pcm) / drain() -> UtteranceEvent*   # 流式类
              transcribe(wav) -> UtteranceEvent*                        # 整段类（HTTP/进程内）
              # UtteranceEvent = {text, start_ms, end_ms, definite}——归一到豆包形状，
              # 上层 _UtteranceBuffer/终断/声纹 零改动
TtsProtocol:  synthesize_stream(text) -> pcm 帧迭代器（WS 类）
              synthesize(text) -> wav（整段/进程内类）
```

- 归一边界在**引擎侧输出**（统一 UtteranceEvent），上层管线不动——与 LLM 侧"归一化回
  OpenAI 形状，agent loop 零改动"同一刀法。
- 本地 ASR 走 transcribe()：终断触发后整段转写（几百 ms~秒级），天然在终断之后工作，
  不参与终断判据。
- 凭据段扩展：`perception.local_asr` / `perception.local_tts`（模型路径/型号），与
  stream_asr / doubao 平级；无凭据=无账号，只有模型文件。

## 6. 分期

- **V1 本地 ASR**：sherpa-onnx SenseVoice 进程内 transcribe；终断后整段转写接回现有管线；
  设置页语音区供应商下拉化（同构 LLM 卡：豆包推荐/讯飞/本地，选型带出所需凭据字段）。
- **V2 本地 TTS**：Spark-TTS(MLX)/Qwen3-TTS-1.7B 实测 → 拍板 → 接 TtsProtocol。
- **V3**：本地流式 ASR（Paraformer streaming）升级位；声纹/唤醒不动。

## 明确不做

- whisper.cpp 作默认（中文标点+静音幻觉违背体验主路径）。
- 企业云语音（Azure Speech/Google STT/Bedrock）——BYOK 个人场景不碰。
- 超前抽 TtsProtocol 而不实测（V2 实测先行，接口跟着实测结论定）。

## 参考

- [sherpa-onnx](https://github.com/k2-fsa/sherpa-onnx) / [官方文档](https://k2-fsa.github.io/sherpa/onnx)
- [FunASR vs whisper.cpp（中文 ASR）](https://www.funasr.com/en/blog/funasr-llama-cpp-whisper-cpp-alternative.html)
- [Qwen3-TTS 官方开源](https://github.com/QwenLM/Qwen3-TTS)
- [2026 Mac 本地 TTS 选型（Murmur）](https://www.murmurtts.com/blog/best-local-tts-models-2026)
- [Spark-TTS 论文](https://arxiv.org/abs/2503.01710)
