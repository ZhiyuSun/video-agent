# 第 8 周收尾后的项目全貌：三个场景、一套底座、两处模型决策循环

> 快照：video-agent #60 合并后（2026-12-25）的架构。本文件不再随代码修改，后续变化写进新的阶段文件，见 [架构演进](README.md)。它接在 [week8.md](week8.md) 之后，补上 #59（知识动画上网页）和 #60（返工改由模型决策）；week8.md 里「任一项低于 7 分就改代码、最多 3 轮」的固定返工已被本文取代，其余渲染、校验和审片细节仍以那份为准。

一句话：**同一个网页和串行队列跑三个场景（长视频切片、主题成片、知识动画），它们共用模型网关、结构化输出、ffmpeg 等底座。大部分步骤的顺序由代码写死，只有两处由模型根据观察决定下一步：主题成片的审片返工（仅命令行）和知识动画的审片返工（网页和命令行都有）。**

## 全貌

![项目全貌架构图](week8-final.svg)

实线是调用方向，虚线是需要人工另外执行的可选步骤。配色沿用前几周：紫色为编排与服务，粉色为调用模型的步骤，青色为宿主控制与运行时，黄色为 Skill，橙色为记录。**粗粉框是模型决策循环**，其中虚线粗框表示网页流程不带。

<details>
<summary>Mermaid 源码</summary>

```mermaid
flowchart TD
    WEB["网页 · static/index.html<br/>三种模式：视频切片 / 主题成片 / 知识动画"]
    CMD["命令行<br/>pipeline.* · clip_cli · cli · render.animation"]

    subgraph SVC["服务（service/ · FastAPI 单进程，Docker Compose 部署）"]
        direction LR
        ADM["准入<br/>邀请码 · 每码每天 3 次<br/>三类任务共用配额"]
        WK["JobWorker<br/>一个串行队列<br/>阶段边界协作取消"]
        SSE["进度<br/>先写 progress.jsonl<br/>再 SSE 推送，断线补发"]
        ADM --> WK --> SSE
    end

    subgraph CLIP["① 长视频切片 · POST /runs"]
        direction TB
        C1["转写 faster-whisper<br/>句级时间戳，断点续跑"]
        C2["模型选一份高光 Skill<br/>分块提候选，附频道偏好"]
        C3["模型逐条审片，最多 2 轮<br/>通过 / 调切点 / 丢弃"]
        C4["ffmpeg 切片 + 烧字幕<br/>clips/clip_NN.mp4"]
        C1 --> C2 --> C3 --> C4
    end

    subgraph GEN["② 主题成片 · POST /videos"]
        direction TB
        G1["模型写分镜<br/>全片画风 + 固定角色"]
        G2["逐镜出图 / 示意图<br/>MiniMax 图片 · 模型写绘图代码"]
        G3["逐镜配音 MiniMax<br/>异步任务台账，可恢复"]
        G4["ffmpeg 合成<br/>运镜 + 字幕 → final.mp4"]
        G1 --> G2 --> G3 --> G4
    end

    subgraph LOOP1["模型决策循环 A · 仅命令行 pipeline.review，网页不带"]
        direction TB
        L1["审片模型看分镜 + 实际图片，选一个动作<br/>改旁白 / 改画面 / 通过"]
        L2["宿主护栏：最多 4 轮，同一（动作, 镜）≤2 次<br/>付费上限 · 通过须过完成契约"]
        L1 --> L2
        L2 -- "重配音或重画这一镜，再审" --> L1
    end

    subgraph ANI["③ 知识动画 · POST /animations"]
        direction TB
        A1["模型写分镜，每镜一句，≤8 句<br/>只配音，不出图"]
        A2["句级时间轴 + 动画 Skill<br/>模型定全片 theme 与逐句动作"]
        A3["模型写 render(t) 代码<br/>离线 Chromium Worker 校验，修 ≤2 次"]
        A4["独立审片：只看抽帧图片<br/>讲对 / 看懂 / 变化 / 转场"]
        A5["选定版本后全量渲染一次<br/>knowledge-animation.mp4"]
        A1 --> A2 --> A3 --> A4
    end

    subgraph LOOP2["模型决策循环 B · 网页和命令行都有"]
        direction TB
        D1["决策模型看分数、问题、历史、余量，选一个工具<br/>revise_code / revise_storyboard / accept"]
        D2["宿主护栏：修改 ≤3 次，同一（动作, 句）≤2 次<br/>4 项都 ≥7 直接接受；预算用完选最高分"]
        D1 --> D2
    end

    subgraph BASE["共用底座"]
        direction LR
        B1["模型网关 runtime/gateway<br/>主备切换 · 重试 · 截止时间 · 成本"]
        B2["结构化输出<br/>strict Schema 校验<br/>错误回喂，次数有上限"]
        B3["工具契约 toolkit/<br/>注册表快照 · 付费额度 · 审计<br/>场景 ②③ 使用"]
        B4["Skill 加载 skills/<br/>按需读正文，记 sha256<br/>场景 ①③ 使用"]
        B5["ffmpeg 封装 · 内容缓存<br/>成片用 ffprobe 验收"]
        B6["runs/&lt;id&gt;/ 运行记录<br/>产物 · 事件 · 状态<br/>Trace（场景 ①③）"]
    end

    WEB --> SVC
    SVC --> CLIP
    SVC --> GEN
    SVC --> ANI
    CMD --> CLIP
    CMD --> GEN
    CMD --> ANI
    G4 -. "可选：人工执行审片命令" .-> LOOP1
    LOOP1 -- "停止后重新合成" --> G4
    A4 --> LOOP2
    D2 -- "改代码 / 改一句分镜" --> A3
    D2 -- "接受某一版" --> A5
    CLIP --> BASE
    GEN --> BASE
    LOOP1 ~~~ BASE
    LOOP2 ~~~ BASE
    A5 --> BASE

    classDef entry fill:#E5E7EB,stroke:#6B7280,color:#111827
    classDef orch fill:#EDE9FE,stroke:#7C3AED,color:#2E1065
    classDef agent fill:#FCE7F3,stroke:#DB2777,color:#500724
    classDef runtime fill:#CCFBF1,stroke:#0D9488,color:#042F2E
    classDef skill fill:#FEF9C3,stroke:#CA8A04,color:#422006
    classDef record fill:#FFEDD5,stroke:#EA580C,color:#431407
    class WEB,CMD entry
    class ADM,WK,C1,C4,G3,G4,A5 orch
    class C2,C3,G1,G2,A1,A2,A3,A4,L1,D1 agent
    class L2,D2,B1,B2,B3,B5 runtime
    class B4 skill
    class SSE,B6 record
    style SVC fill:#F8F5FF,stroke:#7C3AED,color:#4C1D95
    style CLIP fill:#FAFAFA,stroke:#6B7280,color:#111827
    style GEN fill:#FAFAFA,stroke:#6B7280,color:#111827
    style ANI fill:#FAFAFA,stroke:#6B7280,color:#111827
    style LOOP1 fill:#FFF1F7,stroke:#DB2777,stroke-width:4px,stroke-dasharray:8 4,color:#831843
    style LOOP2 fill:#FFF1F7,stroke:#DB2777,stroke-width:4px,color:#831843
    style BASE fill:#F0FDFA,stroke:#0D9488,color:#134E4A
```

</details>

## 三个场景

| 场景 | 网页接口 | 输入 | 固定流程 | 产物 |
| --- | --- | --- | --- | --- |
| ① 长视频切片 | `POST /runs` | 本人视频，≤1 GB、≤30 分钟 | 转写 → 选 Skill 并提高光 → 逐条审片 → 切片 | `clips/clip_NN.mp4` |
| ② 主题成片 | `POST /videos` | 主题 + 15–60 秒 | 分镜 → 出图 / 示意图 → 配音 → 合成 | `final.mp4` |
| ③ 知识动画 | `POST /animations` | 主题 + 15–40 秒 | 分镜 → 配音 → 时间轴与动画分镜 → 写代码并校验 → 审片返工 → 渲染 | `knowledge-animation.mp4` |

命令行还有网页没有的能力：主题成片的审片返工（`python -m pipeline.review`）、按主题定向切片（`pipeline.clip_query`，BM25 + 向量 + RRF）、频道偏好（`python -m memory`）和评测（`evals/`）。图里只画了其中的审片返工。

## 两处模型决策循环

判断标准：**下一步做什么由模型选，还是由代码写死。** 其余调用模型的步骤只负责填内容或给判断，顺序是固定的。

| | A · 主题成片审片返工 | B · 知识动画返工 |
| --- | --- | --- |
| 代码 | `agent/review.py` + `pipeline/review.py` | `render/animation_agent.py` |
| 在哪里能用 | **只有命令行**，成片后手动执行；`POST /videos` 出片前不审 | 网页和命令行都有 |
| 模型看到什么 | 当前分镜、每镜实际图片、历史返工 | 各版分数与问题、历史动作、剩余预算、句子、当前分镜；不看代码和图片 |
| 模型能选什么 | 改旁白、改画面、通过 | `revise_code`、`revise_storyboard`、`accept` |
| 谁来挑毛病 | 同一次调用既审片又决定 | 独立审片员打分，决策模型另行调用 |
| 次数上限 | 最多 4 轮；同一（动作, 镜）≤2 次；付费额度 | 修改 ≤3 次（最多 4 版）；同一（动作, 句）≤2 次；连续 2 次出错即停 |
| 宿主何时收尾 | 通过须过完成契约（逐镜签字 + 图片、配音证据）；其他停止原因也会合成，但不写 `completion.json` | 4 项都 ≥7 直接接受，不问决策模型；预算用完或连续出错，选总分最高的已审版本 |

两处共同点：改动都经 `ToolRuntime.invoke` 执行并写入 `tool_calls.jsonl`，模型绕不过宿主的次数和参数检查。

**不算决策循环的地方**：切片审片（每条 ≤2 轮，模型给通过、调切点或丢弃的判决，流程固定）、结构化输出的校验回喂、动画代码校验失败后的修复。它们有循环，但下一步由代码决定。

## #59、#60 改了什么

| PR | 改动 | 关键规则 |
| --- | --- | --- |
| #59 知识动画上线 | `POST /animations`、网页第三种模式、`pipeline/animation.py` 供网页和 CLI 共用 | 与另两类任务共用配额、串行 worker、SSE 和取消；只配音不出图，每镜一句、全片 ≤8 句；候选版本只抽帧，选定后才全量渲染一次 |
| #59 视觉主题 | `render/theme.py`：模型按题材定全片配色、字体类型和风格 | 宿主校验色值格式和正文对比度 ≥4.5:1，之后代码、审片、渲染都用同一份 |
| #59 部署 | 镜像装 Playwright 的 Chromium，改用非 root 用户 | Chromium 沙箱默认开启；启动失败会报错，只能显式设 `ANIMATION_CHROMIUM_SANDBOX=0` 关闭，不会静默降级 |
| #60 模型决策返工 | `render/animation_agent.py`：三个工具 + 决策循环 | `revise_storyboard` 没有旁白字段，因为配音已付费；每版保存自己的分镜和代码，接受旧版不会错配 |
| #60 工具契约 | `toolkit/` 拆出公共 `RunContext` | 工具契约不再只服务逐镜素材，动画返工也能复用 |

## 共用底座

| 模块 | 负责 | 谁在用 |
| --- | --- | --- |
| `service/` | 准入与配额、串行 worker、SSE 进度、取消、重启补终态 | ①②③ 的网页任务 |
| `runtime/gateway.py` | 主备切换、重试、截止时间、用量与成本 | 所有模型调用 |
| `agent/validated_generation.py` | Schema 校验、错误回喂、次数上限 | 分镜、选 Skill、高光、动画分镜、动画审片等；切片审片和两处决策循环各自校验 |
| `toolkit/` | 工具注册表与快照、参数校验、付费额度、审计 | ②③；① 直接调 ffmpeg，不经过这层 |
| `skills/` | 按需加载 `SKILL.md`，记录 sha256 | ① 由模型从两份高光 Skill 里选；③ 固定用 `knowledge-animation` |
| `tools/ffmpeg.py` | 切片、合成、字幕、时长与音视频流验收 | ①②③ |
| `toolkit/cache.py` | 图片、配音、转写按内容哈希复用 | ①②③ |
| `runtime/trace.py` | 阶段树、耗时、费用、模型输入输出 | ①③；③ 从动画阶段开始，前面的分镜和配音看 `events.jsonl` 与 `tool_calls.jsonl` |

## 决策返工留下的记录（本次新增）

| 文件 | 内容 |
| --- | --- |
| `animation-review.json` | 新增 `decisions`：来源（模型或宿主）、工具、参数、理由、结果；`stop_reason`、`selected_round` |
| `animation-tools.json` | 本次返工用的工具快照 |
| `review/r<N>/storyboard.json` | 该版使用的动画分镜，与同目录 `render.js` 配对 |
| `trace.jsonl` | 新增 `agent.decide`（观察与选择）和 `agent.tool`（执行结果） |

## 结果与已知边界

- 知识动画「杠杆为什么能省力？」30 秒（#59）：本机 136.91 秒跑完，腾讯云 300.70 秒跑完，都只有一次全量渲染。这组数据早于视觉主题改版和 #60。云端 Chromium 沙箱起不来，已显式关闭，依靠 Worker、CSP、断网、SVG 白名单和单帧超时约束，隔离弱于开启沙箱。
- 决策返工（#60）的完整真跑中，初版 4 项都达到 7 分，由宿主直接接受，**决策模型没有被调用**。另用 #57 的真实审片数据单独调用过一次决策模型，它选了 `revise_code`，输出合法，但没有执行工具。三个工具连续执行目前只有假模型测试覆盖。
- 因此还不能说模型决策比固定返工效果更好：#60 只跑了一次，视觉主题规划也和 #57 不同。
- 网页的主题成片不审片，质量依赖分镜校验和合成验收。
- 主题成片没有接入 Trace。
- 仍是单进程、单 worker，三类任务互相排队；取消只在阶段边界生效，动画返工期间点取消要等到渲染阶段开始前。
