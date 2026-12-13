# 第 5 周架构：长视频切片 Agent——同一套基础设施的第二个场景

> 快照：第 5 周结束时（2026-12-13）的架构。本文件不再随代码修改，后续变化写进新的阶段文件，见 [架构演进](README.md)。分镜生成、工具运行层、审片循环的主体见 [week1.md](week1.md)、[week2.md](week2.md)、[week3.md](week3.md)、[week4.md](week4.md)。

一句话：**输入一段长视频，输出带标题、带字幕的高光短片。新增 ASR、分块、检索和长期记忆，模型只在「挑高光 / 选段」「审片」「提炼偏好」三处做判断；坐标换算、时长与标题约束、去重、切片和验收都由代码完成。**

## 调用链

![第 5 周架构图](week5.svg)

实线是调用方向，虚线是落盘记录或偏好注入。配色沿用前几周：紫色为编排，粉色为 Agent 决策，蓝色为 ASR 与记忆，青色为外部能力适配，珊瑚色为外部服务和本地模型，橙色为记录。本周新增或改动的节点标了「新」。

<details>
<summary>Mermaid 源码</summary>

```mermaid
flowchart TD
    VID["长视频（本人或授权素材）"]

    subgraph ASR["新 · ASR 与坐标系（clip_cli.py · pipeline/transcript.py · tools/asr.py）"]
        direction TB
        EXT["ffprobe 校验 → 抽 16 kHz 单声道 wav"]
        FW["本地 faster-whisper<br/>VAD + 词级时间戳，按句末标点切句"]
        CK["逐句追加 transcript.partial.jsonl<br/>换行符为提交边界，续跑截半行接编号"]
        EXT --> FW --> CK
    end

    VID --> EXT
    CK -.-> TJ["transcript.json<br/>句 id / start / end / text<br/>按音频哈希 + 模型 + 语言缓存"]

    MEM["新 · memory/（频道长期记忆）<br/>类型化偏好：标题风格、标题字数、时长、禁用词<br/>反馈提炼 → proposed → 人工 approve 才生效"]

    subgraph AG["Agent 决策（agent/ · prompts/）"]
        direction TB
        GV["新 · validated_generation.py<br/>通用 生成 → 校验 → 回喂修复<br/>分镜、高光、定向选段、偏好提炼共用"]
        HL["新 · highlights<br/>每块 ≤3 条：起止句 ID、标题、理由、score（带锚点）"]
        QS["新 · clip_query<br/>只看召回窗口，0–1 条，不能跨窗口"]
        RV["新 · clip_review<br/>片内 + 前 5 后 3 句：ok / adjust / drop<br/>窗口内调整、复审 ≤2 轮、旧切点 superseded"]
    end

    subgraph PIPE["编排（pipeline/）"]
        direction TB
        CHK["新 · highlights.py<br/>DeepSeek V4 tokenizer 按预算分块、块间重叠<br/>超预算拒发；同分按块轮转去重取前 5"]
        RET["新 · retrieval.py<br/>40 秒滑窗；jieba+BM25 与 bge-small-zh 余弦各取 20<br/>RRF k=60 取前 3（numpy，无向量库）"]
        CLIP["新 · clips.py · review_and_render<br/>先审字幕，全部通过后再渲染、原子发布"]
    end

    TJ --> CHK
    TJ --> RET
    CHK --> HL
    RET --> QS
    HL --> GV
    QS --> GV
    CHK -.-> HJ["highlights.json<br/>候选、成本、所用偏好 ID 与哈希"]
    HJ --> CLIP
    QS --> CLIP
    CLIP --> RV
    MEM -.->|"approved 偏好：进提示词 + 进代码校验"| HL
    MEM -.-> QS
    MEM -.-> RV

    subgraph AD["外部能力适配（tools/ffmpeg.py）"]
        FF["新 · render_clip<br/>重编码精确切片；ffconcat 字幕轨对齐到帧<br/>ffprobe 核时长与音视频流"]
    end

    CLIP --> FF
    GV --> DS["DeepSeek（主备网关，沿用第 1 周）"]
    RET --> FE["fastembed ONNX<br/>bge-small-zh-v1.5"]
    FF --> FFM["ffmpeg / ffprobe"]

    FF -.-> CJ["clips/clip_NN.mp4 · clips.json<br/>计划/实际时长、sha256"]
    RV -.-> CR["clip_review.json<br/>每轮决策、superseded 切点"]

    classDef entry fill:#E5E7EB,stroke:#6B7280,color:#111827
    classDef orch fill:#EDE9FE,stroke:#7C3AED,color:#2E1065
    classDef agent fill:#FCE7F3,stroke:#DB2777,color:#500724
    classDef tk fill:#DBEAFE,stroke:#2563EB,color:#172554
    classDef runtime fill:#CCFBF1,stroke:#0D9488,color:#042F2E
    classDef model fill:#FFE4DE,stroke:#E8604C,color:#4A1209
    classDef record fill:#FFEDD5,stroke:#EA580C,color:#431407
    class VID entry
    class CHK,RET,CLIP orch
    class GV,HL,QS,RV agent
    class EXT,FW,CK,MEM tk
    class FF runtime
    class DS,FE,FFM model
    class TJ,HJ,CJ,CR record
    style AG fill:#FFF5FA,stroke:#DB2777,color:#831843
    style PIPE fill:#F8F5FF,stroke:#7C3AED,color:#4C1D95
    style ASR fill:#F5F9FF,stroke:#2563EB,color:#1E3A8A
    style AD fill:#F2FDFB,stroke:#0D9488,color:#134E4A
```

</details>

## 两个入口

| 入口 | 命令 | 流程 |
| --- | --- | --- |
| 自动挑高光 | `python clip_cli.py <视频>` → `python -m pipeline.highlights runs/<id>` → `python -m pipeline.clips runs/<id> <视频>` | 转写 → 按预算分块，每块提候选 → 合并去重取前 5 → 审片 → 切片 |
| 定向切片 | `python -m pipeline.clip_query runs/<id> "主题"` | 混合检索前 3 个窗口 → 模型选 0–1 段 → 审片 → 切片；没讲过的主题返回「没找到」 |

偏好管理：`python -m memory --channel <名> set|propose|approve|show`。

## 各层职责（本周新增）

| 层 | 模块 | 负责 | 不负责 |
| --- | --- | --- | --- |
| ASR | `pipeline/transcript.py`、`tools/asr.py` | 抽音频、本地 faster-whisper 转写、按音频哈希缓存、逐句 checkpoint 续跑、产物校验（id 连续、时间不重叠） | 判断内容 |
| 编排 | `pipeline/highlights.py` | token 预算分块（官方 tokenizer、块间重叠、超预算拒发）、每块上下文报告、合并去重 | 判断哪段是高光 |
| 编排 | `pipeline/retrieval.py` | 滑窗段落、BM25 + 向量检索、RRF 融合、向量缓存 | 选切点 |
| 编排 | `pipeline/clips.py` | 先审后渲染，全部验收通过才原子发布 | 审片判断 |
| Agent | `agent/validated_generation.py` | 与产物无关的生成 → 校验 → 回喂修复循环 | 具体校验规则 |
| Agent | `agent/highlights.py`、`agent/clip_query.py` | 候选 schema、按时间轴校验 id 与时长、偏好约束 | 换算秒数以外的坐标 |
| Agent | `agent/clip_review.py` | 脱离上下文能否看懂：ok / adjust / drop；窗口内调整、复审、记录 superseded | 渲染 |
| 记忆 | `memory/` | 类型化频道偏好；proposed → approve 才生效；来源、审批人、哈希 | 自由文本记忆 |
| 外部适配 | `tools/ffmpeg.py` · `render_clip` | 重编码精确切片、帧对齐字幕轨、ffprobe 验收 | — |

## 关键规则

**模型给句子 ID，代码算秒数**：所有切点都以 ASR 句子为坐标。ID 可以校验（是否在本块或窗口内、起止顺序），时长由代码按时间轴计算，天然吸附到句子边界；有时长偏好时，代码还会给每一行预先算出允许的末句 ID 范围。

**必需上下文超预算就拒发，不静默截断**：规则加本块字幕超出预算时直接报错；修复轮追加消息后，发出前也再检查一次。每块写上下文报告，记录各部分 token、是否发出、成本。

**分块要和合并策略一起设计**：第一版合并按分数降序、同分按时间升序，模型打分扎堆，导致 5 条全落在前 12.5 分钟。修法：给 score 写锚点，同分时优先入选次数少、离已选位置远的块。

**先审字幕，再渲染**：文字审片便宜，切点定稳后再重编码。审片只能在「前 5 后 3 句」窗口内调整，调整后必须复审，最多 2 轮，已审切点不能重复提。完成由 ffprobe 证据判定。

**混合检索只比名次**：BM25 抓原话和专有名词，向量抓换了说法的问题；两边分数量纲不同，用 RRF 融合。BM25 只保留至少命中一个词的段落。几百个段落用 numpy 暴力算余弦，不引入向量库。

**长期记忆：可以被动提炼，但生效必须人工确认**：反馈经模型提炼成类型化偏好后是 proposed，`approve` 之后才进入后续 run；生效偏好既进提示词，也进代码校验；`highlights.json` 记录所用偏好的 ID 和文件哈希。

## 一次运行留下什么（本周新增）

| 文件 | 内容 |
| --- | --- |
| `audio.wav`、`transcript.partial.jsonl`、`transcript.input.json` | 抽出的音频、逐句断点、断点对应的输入身份 |
| `transcript.json`、`clip_source.json` | 句级字幕；源视频路径、大小、mtime 与音频哈希 |
| `highlights.json`、`highlights.context/chunk-NNN.json` | 合并后的候选、成本、所用偏好；每块上下文报告 |
| `clip_review.json` | 每条候选每轮的审片决策、superseded 切点 |
| `clips/clip_NN.mp4`、`clips.json` | 成片，计划/实际时长与 sha256 |
| `queries/<hash>/query.json` | 定向切片的召回段落、窗口、选段轮次和结果 |

## 第 5 周做题顺序

| 题 | 内容 | PR |
| --- | --- | --- |
| 5-0 ASR | 本地 faster-whisper、音频哈希缓存、逐句断点续跑 | #40 |
| 5-1 分块 + 候选高光（4-1） | token 预算分块、通用修复循环、合并去重 | #41 |
| 5-2 审片 + 切片（4-2 最小版） | 先审后切、窗口内调整与复审、精确切片与字幕 | #42 |
| 5-3 定向切片（4-4 RAG） | BM25 + bge 向量 + RRF，8 题 Recall@3 | #43 |
| 5-4 长期记忆（4-3） | 频道偏好、审批与来源、代码强制执行 | #44 |

## 结果与已知边界

- 29 分 17 秒视频：912 句；6 块 18 条候选合并为 5 条，8 次模型请求约 $0.003；5 条 MP4 全部通过审片（1 条往前扩一句铺垫后复审通过），时长误差 ≤0.02 秒。
- Recall@3（单条视频、8 道人工题，命中为正长度交集）：BM25 6/8、向量 7/8、混合 8/8。
- 偏好「最长 60 秒 + 标题禁用词」在新 run 中生效，5 条候选 22.7–39.0 秒。
- 已知边界：whisper 段尾无标点的词会单独成「句」；审片可能偏宽松（5 条里 4 条首轮通过），未用人工标注校准；审片没写事件和成本；扩展后的切点可能与相邻片重叠；检索命中标准偏宽松且只测了一条视频；被覆盖的旧偏好在 index 中仍显示 approved。第 6 周用 2–3 段视频的人工标注做切片评测（时间 IoU、precision / recall）。
