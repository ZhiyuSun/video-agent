# 第 2 周架构：从分镜到有声成片的工具层

> 快照：第 2 周结束时（2026-12-10）的架构。本文件不再随代码修改，后续变化写进新的阶段文件，见 [架构演进](README.md)。分镜生成链路（第 1 周）没有结构变化，见 [week1.md](week1.md)；本周只在它外面加了整次预算。

一句话：**模型只表达意图（第几镜、做什么），资源定位、校验、花钱的闸门和留痕都在工具运行层；外部能力适配层只负责把一个供应商或一个命令行工具调对。**

## 调用链

![第 2 周架构图](week2.svg)

实线是调用方向，虚线是落盘记录。颜色沿用第 1 周：灰色为入口，紫色为编排，蓝色为工具运行层（本周新增，相当于第 1 周 Agent 层的位置），青色为外部能力适配，珊瑚色为外部服务和子进程，橙色为记录。依赖方向固定为 `pipeline → toolkit → tools`，`tools/` 不引用上层。

<details>
<summary>Mermaid 源码</summary>

```mermaid
flowchart TD
    CLI["cli.py<br/>主题 → storyboard.json<br/>（第 1 周链路，--max-seconds 整次预算）"]
    VIDEO["pipeline/video.py<br/>一条命令：出图 → 配音 → 合成<br/>--no-cache、--paid-call-limit"]
    CLI -->|"runs/#lt;run_id#gt;/storyboard.json"| VIDEO

    VIDEO -->|"每镜一次 ToolCall"| RT

    subgraph TK["工具运行层（toolkit/）"]
        direction TB
        REG["registry.py<br/>(name, version) 注册<br/>每个 run 固定只读快照 → tools.json"]
        RT["runtime.py · invoke()<br/>prepare：查快照、停用开关、Schema 校验、付费闸门<br/>execute：只调 handler<br/>finalize：校验输出、组装结果"]
        MEDIA["media.py<br/>三个工具：generate_shot_image、synthesize_shot_voice（paid）<br/>render_video（local_write）"]
        CACHE["cache.py<br/>key = sha256(实际请求体 + cache_version)<br/>命中前校验产物哈希"]
        COMP["composition.py<br/>每镜时长 = max(分镜, 实测配音)<br/>合成总时限 300 秒"]
        REG --> RT
        RT --> MEDIA
        MEDIA --> CACHE
        MEDIA --> COMP
    end

    subgraph AD["外部能力适配（tools/）"]
        direction TB
        MM["minimax.py<br/>站点与 key、base_resp 判定<br/>只对明确限流有界重试、按站点计价"]
        IMG["image.py<br/>image-01，拿到 URL 立即下载"]
        TTS["tts.py<br/>speech-2.8-turbo，hex 输出"]
        FF["ffmpeg.py<br/>argv 不经 shell、路径限定在 run 目录<br/>进程组超时 killpg、ffprobe 验产物"]
        IMG --> MM
        TTS --> MM
    end

    MEDIA --> IMG
    MEDIA --> TTS
    COMP --> FF

    MM --> MINIMAX["MiniMax<br/>文生图 / 同步 T2A"]
    FF --> FFBIN["ffmpeg / ffprobe 子进程"]

    RT -.-> AUDIT["tool_calls.jsonl<br/>decision / execution 分开记<br/>付费名额先占后用，按值脱敏"]
    REG -.-> SNAP["tools.json<br/>版本 + Input Schema 指纹"]
    MEDIA -.-> MAN["images.json、voice.json<br/>每镜状态、trace、费用和币种"]
    COMP -.-> REND["render.json + final.mp4<br/>成功记 sha256，失败记错误码和阶段"]
    CACHE -.-> CDIR["cache/image、cache/voice<br/>跨 run 复用"]

    classDef entry fill:#E5E7EB,stroke:#6B7280,color:#111827
    classDef orch fill:#EDE9FE,stroke:#7C3AED,color:#2E1065
    classDef agent fill:#DBEAFE,stroke:#2563EB,color:#172554
    classDef runtime fill:#CCFBF1,stroke:#0D9488,color:#042F2E
    classDef model fill:#FFE4DE,stroke:#E8604C,color:#4A1209
    classDef record fill:#FFEDD5,stroke:#EA580C,color:#431407
    class CLI entry
    class VIDEO orch
    class REG,RT,MEDIA,CACHE,COMP agent
    class MM,IMG,TTS,FF runtime
    class MINIMAX,FFBIN model
    class AUDIT,SNAP,MAN,REND,CDIR record
    style TK fill:#F5F9FF,stroke:#2563EB,color:#1E3A8A
    style AD fill:#F2FDFB,stroke:#0D9488,color:#134E4A
```

</details>

## 各层职责

| 层 | 模块 | 负责 | 不负责 |
| --- | --- | --- | --- |
| 入口 | `cli.py` | 生成分镜，`--max-seconds` 整次预算 | 出图、配音、合成 |
| 编排 | `pipeline/` | 按镜构造 `ToolCall`，依次出图 → 配音 → 合成，任一步失败即停 | 校验参数、决定能否执行 |
| 工具运行层 | `toolkit/` | 注册表与 run 快照；`invoke()` 的 prepare / execute / finalize；付费闸门、审计、脱敏；缓存；时长对齐与合成总时限 | 供应商协议细节 |
| 外部能力适配 | `tools/` | MiniMax 请求、`base_resp` 判定、按站点计价、有界限流重试；ffmpeg argv、路径边界、进程组超时、ffprobe | 业务规则、预算、审计 |

## 一次工具调用怎么走

1. **prepare**：在本 run 的快照里找工具 → 查停用开关（构造参数 + `VIDEO_AGENT_DISABLED_TOOLS`）→ 按 Input Schema 严格校验（`extra=forbid`、`strict`，镜头范围用 validation context）→ 付费工具先查缓存，未命中时检查付费名额。任何一步失败都不进 execute，返回结构化错误（参数错误带字段路径和原因，不回显输入）。
2. **execute**：只调用 handler。付费名额在调用前写入账本并 `fsync`；供应商明确拒绝时释放，结果未知时保留。
3. **finalize**：按 Output Schema 校验返回值，组装给调用方的结果。决策和执行分别写入 `tool_calls.jsonl`。

## 关键规则

**重试看副作用**

| 情况 | 能否重试 | 原因 |
| --- | --- | --- |
| 付费工具，供应商明确限流（出图 1002，配音 1002 / 1039） | 能，工具内有界重试 | 请求被拒，没有生成 |
| 付费工具，超时、断网、下载失败、未知响应 | 不能 | 可能已生成并扣费 |
| 本地合成超时 | 能 | 只消耗本地算力 |

runtime 按 `risk` 兜底：`paid` 工具只认明确限流，工具自报可重试也会被覆盖。

**花钱的闸门**：每个 run 的付费调用次数默认上限为镜头数 × 2；缓存命中不占名额；超限返回 `APPROVAL_REQUIRED`，操作员用 `--paid-call-limit` 显式提高，批准人和规则来源写入审计。

**时长以实测为准**：每镜时长取 `max(分镜秒数, ffprobe 测得的配音时长)`，向上取整到整帧；`total_seconds` 是目标，不是硬约束。

**完成看产物**：成片先拼到临时文件，ffprobe 确认有视频流和音频流、时长在 0.3 秒容差内，才发布 `final.mp4` 并在 `render.json` 记 sha256。

**超时与取消**：模型调用每轮取 min(60 秒, 整次剩余)，HTTP 层逐块检查绝对截止时间；ffmpeg 在独立进程组中运行，超时杀整组，合成总时限 300 秒。

## 一次运行留下什么（本周新增）

| 文件 | 写入时机 | 用途 |
| --- | --- | --- |
| `tools.json` | 首次调用工具前 | 本 run 固定的工具版本和 Input Schema 指纹，重开时按它加载 |
| `tool_calls.jsonl` | 每次调用 | decision（允许 / 拒绝 / 需批准、原因、名额）和 execution（结果、错误码、耗时、参数哈希） |
| `images.json`、`voice.json` | 每镜完成或失败 | 状态（success / cached / failed）、trace、费用和币种；配音另记分镜秒数与实测秒数之差 |
| `images/`、`audio/`、`segments/` | 每镜 | 逐镜素材和渲染片段，第 3 周单镜返工时只重做一镜 |
| `render.json`、`final.mp4` | 合成结束 | 成功记各镜时长、成片时长和 sha256；失败记错误码、阶段、镜头和已用秒数 |
| 项目级 `cache/` | 付费生成成功后 | 跨 run 复用的素材和元数据 |

## 第 2 周做题顺序

| 题 | 内容 | 落到哪里 |
| --- | --- | --- |
| 0a / 0b / 0c | 出图、配音、合成，一条命令出 MP4 | `tools/`、`pipeline/` |
| 2-1 | 工具 Input / Output / Error Schema，ExecutionContext | `toolkit/definition.py`、`toolkit/media.py` |
| 2-2 | 注册表、run 快照、三段式 invoke | `toolkit/registry.py`、`toolkit/runtime.py` |
| 缓存 | 内容哈希缓存（6-2 思路提前） | `toolkit/cache.py` |
| 2-5 | 进程组超时、合成总时限、模型调用端到端预算 | `tools/ffmpeg.py`、`runtime/deadline_http.py`、`runtime/storyboard_run.py` |
| 2-4 | 风险分级、付费闸门、决策 / 执行审计、按值脱敏 | `toolkit/runtime.py`、`toolkit/audit.py`、`runtime/redaction.py` |

## 已知边界

- 还没有模型调用这些工具：调用方仍是代码写死的流水线。第 3 周「审片 → 返工某一镜」接上后，工具运行层才成为模型的安全边界。
- 付费调用的文件锁持有到调用结束，同一 run 的付费调用完全串行；并发出图（第 5 周）需要改成两阶段。
- 两个进程同时冷启动同一个缓存 key 会各自付费。
- 显式 transport 后 httpx 不读取 `HTTPS_PROXY`；MiniMax 还没接截止时间 transport。
- 配音实测约 3 字/秒，分镜校验假设 4.5 字/秒，成片普遍长于目标时长（第 4 周校准）。
