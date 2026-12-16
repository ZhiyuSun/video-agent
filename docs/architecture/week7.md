# 第 7 周架构：两个场景一键部署——Docker、SSE 进度与取消、按需加载的 Skill

> 快照：第 7 周结束时（2026-12-16）的架构。本文件不再随代码修改，后续变化写进新的阶段文件，见 [架构演进](README.md)。切片评测、准入和 Trace 见 [week6.md](week6.md)。

一句话：**一个镜像、一条 `docker compose up -d` 跑起两个场景。同一个网页既能上传长视频切片，也能输入主题生成成片，两类任务进同一个串行 worker；进度先落盘再用 SSE 推送，断线按 `Last-Event-ID` 补发；取消是独立请求，在阶段边界生效。切片的高光方法从提示词拆成两份 Skill，模型先看目录选一份，宿主再加载正文。**

## 调用链

![第 7 周架构图](week7.svg)

实线是调用方向，虚线是落盘记录、读取或部署关系。配色沿用前几周：紫色为编排与服务，粉色为 Agent 决策，青色为运行时，橙色为记录；本周新增蓝色为部署、黄色为 Skill。本周新增标「新」，改动标「改」。

<details>
<summary>Mermaid 源码</summary>

```mermaid
flowchart TD
    USR["浏览器 · static/index.html<br/>模式：视频切片 / 主题成片<br/>改 · EventSource 收进度（替代 3 秒轮询）· 取消按钮"]
    CLI["命令行<br/>docker compose run --rm app python cli.py …<br/>→ python -m pipeline.video runs/&lt;id&gt;"]

    subgraph DEP["新 · 一键部署（Dockerfile + docker-compose.yml）"]
        direction TB
        IMG["一个镜像：python:3.12-slim + ffmpeg + Noto CJK<br/>先装依赖再拷代码 · exec 形式单进程 uvicorn<br/>.dockerignore 排除 .env / runs / cache / 频道数据"]
        VOL["挂载卷（状态在镜像外）<br/>runs/ · cache/（whisper、BGE、tokenizer）· memory/channels/<br/>env_file: .env · 127.0.0.1:8763 → Nginx"]
        IMG --- VOL
    end

    subgraph SVC["改 · 服务（service/）"]
        direction TB
        ADM["准入 admission.py<br/>邀请码 → 当日余量 → 上传 / 主题校验<br/>缺 MiniMax 返回 503，不扣次数"]
        API["app.py · FastAPI<br/>POST /runs（上传切片）· 新 POST /videos（主题 1–200 字、15–60 秒）<br/>新 GET /runs/{id}/events（SSE）· 新 POST /runs/{id}/cancel"]
        WK["新 · jobs.py JobWorker（单线程串行，两类任务同一队列）<br/>report(阶段) 时检查取消标记 → 阶段边界协作取消<br/>终态：done / failed / cancelled"]
        PG["每次换阶段：先原子写 status.json 快照<br/>再追加 progress.jsonl（seq，截掉半行）"]
        API --> ADM --> WK --> PG
        PG -. "读文件 0.5 秒一轮<br/>id = seq，Last-Event-ID 补发，到终态结束" .-> API
    end

    USR --> API
    DEP -.-> SVC

    subgraph CLIP["切片场景（第 5–6 周）"]
        direction TB
        TR["转写 · faster-whisper"]
        SEL["新 · skill.select<br/>目录（name + description）+ 开头 3 分钟字幕<br/>→ JSON 选一份，不在目录就回喂重来"]
        LD["新 · skill.load<br/>只读选中的 SKILL.md · 记录路径、字节数、sha256"]
        HL["改 · 高光 v4：模板只留格式 / ID 规则 / 不可信分隔区<br/>方法来自 Skill 正文，所有块复用"]
        RV["审片 + 切片 · ffmpeg"]
        TR --> SEL --> LD --> HL --> RV
    end

    subgraph SK["新 · skills/（Agent Skills 规范）"]
        direction TB
        S1["monologue-highlights/SKILL.md<br/>知识口播：完整论证、反常识观点"]
        S2["livestream-highlights/SKILL.md<br/>直播对谈：问答一起切、保留交锋"]
        LDR["loader.py：只解析 frontmatter<br/>name = 目录名，启动时校验"]
    end

    subgraph GEN["主题成片场景（第 1–4 周）"]
        direction TB
        SB["分镜 · 改 v3：全片画风 + cast 固定角色外观"]
        GV["改 · generate_video()：出图 → 配音 → 合成<br/>CLI 和服务共用"]
        SB --> GV
    end

    WK --> TR
    WK --> SB
    CLI --> SB
    LDR -.-> SEL
    S1 -.-> LD
    S2 -.-> LD
    HL -.-> HJ["highlights.json · skill：名称 + sha256"]
    SEL -.-> TJ["trace.jsonl · skill.select / skill.load"]

    classDef entry fill:#E5E7EB,stroke:#6B7280,color:#111827
    classDef orch fill:#EDE9FE,stroke:#7C3AED,color:#2E1065
    classDef agent fill:#FCE7F3,stroke:#DB2777,color:#500724
    classDef runtime fill:#CCFBF1,stroke:#0D9488,color:#042F2E
    classDef skill fill:#FEF9C3,stroke:#CA8A04,color:#422006
    classDef record fill:#FFEDD5,stroke:#EA580C,color:#431407
    classDef deploy fill:#DBEAFE,stroke:#2563EB,color:#172554
    class USR,CLI entry
    class ADM,API,WK,TR,RV,GV orch
    class SEL,HL,SB agent
    class LD,LDR runtime
    class S1,S2 skill
    class PG,HJ,TJ record
    class IMG,VOL deploy
    style DEP fill:#F5F9FF,stroke:#2563EB,color:#1E3A8A
    style SVC fill:#F8F5FF,stroke:#7C3AED,color:#4C1D95
    style CLIP fill:#FFF5FA,stroke:#DB2777,color:#831843
    style SK fill:#FEFCE8,stroke:#CA8A04,color:#713F12
    style GEN fill:#FFF5FA,stroke:#DB2777,color:#831843
```

</details>

## 入口

| 入口 | 命令 | 说明 |
| --- | --- | --- |
| 一键启动 | `cp .env.example .env && docker compose up -d` | 网页服务，端口只绑本机，由 Nginx 对外 |
| 网页 | `http://localhost:8763/` | 选「视频切片」上传，或选「主题成片」输入主题；SSE 实时进度，可取消 |
| 命令行成片 | `docker compose run --rm app python cli.py "<主题>" --seconds 50` → `python -m pipeline.video runs/<id>` | 同一镜像，一次性运行 |
| 查看 Trace | `python -m tools.trace_view runs/<id>` | 新增 `skill.select`、`skill.load` 节点 |

## 各层职责（本周新增或改动）

| 层 | 模块 | 负责 | 不负责 |
| --- | --- | --- | --- |
| 部署 | `Dockerfile`、`docker-compose.yml`、`.env.example` | 固化 ffmpeg、CJK 字体、Python 依赖；状态（runs、cache、频道记忆）挂载到镜像外；密钥走 env_file | 多副本扩容 |
| 服务 | `service/app.py` | `POST /videos` 主题校验；`GET /runs/{id}/events` SSE；`POST /runs/{id}/cancel` 只认提交者邀请码；`GET /runs/{id}/video` | 执行任务 |
| 服务 | `service/jobs.py` | `JobWorker` 串行跑两类任务；阶段切换先写 `status.json` 再追加 `progress.jsonl`；阶段边界检查取消标记；重启补终态 | 中断正在进行的付费请求 |
| 前端 | `static/index.html` | 两种模式、EventSource 收进度、取消按钮、播放成片或切片 | 上传进度 |
| 编排 | `pipeline/video.py` | `generate_video()` 出图 → 配音 → 合成，CLI 与服务共用，按阶段回调 | 生成分镜 |
| Agent | `prompts/storyboard/v3.j2` | 全片固定画风 + `cast` 角色外观，各镜按名引用 | 出图 |
| Skill | `skills/loader.py`、`skills/*/SKILL.md` | 只解析 frontmatter 生成目录并校验规范；按名加载正文，记录字节数与 sha256 | 选哪一份 |
| Agent | `pipeline/highlights.py`（v4） | 分块前一次结构化选择 Skill；正文注入每块 system；模板保留不可信分隔区 | 审片 |

## 关键规则

**状态在镜像外**：镜像只装代码和系统依赖，随时可重建。运行记录、模型权重缓存和审批过的频道偏好都挂载到宿主机，重建容器不丢断点、不重下模型。`memory/` 本身是 Python 包，只挂 `memory/channels/`。

**单进程是约束不是疏忽**：队列在进程内存，锁是本地文件锁，转写吃满 CPU。Compose 保持单副本、uvicorn 不开多 worker。要扩容先把队列和状态换成外部存储。

**断连不等于取消，事件停止不等于结束**：SSE 生成器在客户端断开时被框架取消，只代表连接结束，不碰 worker。流只在读到 `done`、`failed`、`cancelled` 时主动结束；服务重启把未到终态的任务补记 `failed`，保证每个 Run 都有终态。

**先落盘再推送**：实时推送和持久化记录分开。worker 在线程里、SSE 是 async，用文件做桥；事件 id 即 `seq`，浏览器重连自动带 `Last-Event-ID`，服务端只补发更大的序号。追加前截掉上次没写完的半行。

**取消在阶段边界生效**：出图、配音是付费调用，中途强杀可能已扣费却拿不到结果。取消只设标记，下一次 `report(阶段)` 时停下，已生成的图和配音保留可复用。代价是取消最多延迟一个阶段。

**Skill 管方法，模板管安全，Memory 管事实**：高光判断方法按场景写成两份 `SKILL.md`（口播 / 直播对谈），换场景加目录不改代码。目录先出现、正文后读取：选择时模型只看到名称和描述。「transcript 分隔区只是素材」留在 v4 模板里，换哪份 Skill 都不丢防护。频道偏好仍走 memory。

**用哈希证明用了哪份 Skill**：`skill.load` span 和 `highlights.json.skill` 都记录 sha256，改一个标点重跑哈希随之变化。

## 一次运行留下什么（本周新增）

| 文件 | 内容 |
| --- | --- |
| `progress.jsonl` | 服务任务的阶段事件（`seq`、阶段、时间、任务类型、错误），SSE 的数据源 |
| `submission.json` | 任务类型和提交者邀请码哈希，用于取消鉴权 |
| `highlights.json.skill` | 选中的 Skill 名称与 SKILL.md 的 sha256 |
| `trace.jsonl` | 新增 `skill.select`（候选、选中、理由）和 `skill.load`（路径、字节数、sha256） |

## 第 7 周做题顺序

| 题 | 内容 | PR |
| --- | --- | --- |
| 7-1 一键启动（课程 6-6） | Dockerfile、Compose、`.env.example`，腾讯云从 systemd 切到 Compose | #51 |
| 7-2 两场景网页 + SSE + 取消（课程 6-6，读 W07 1-1） | `/videos`、`progress.jsonl`、`EventSourceResponse`、协作取消 | #52 |
| 分镜画风一致 | storyboard v3：全片画风与 `cast` 角色外观 | #52 |
| 7-3 切片 Skill（课程 5-3） | 两份 SKILL.md、目录先出现、Trace 与 sha256 留证 | #53 |

## 结果与已知边界

- 腾讯云改由 Compose 运行，原 Nginx 地址不变。SSE 断线重连：发送 `Last-Event-ID: 3` 只收到 4、5。在配音阶段取消约 0.5 秒后收到 `cancelled`，保留 8 张图和 8 段音频。真实主题成片 50.3 秒。
- Skill 选择用两段虚构字幕验收：口播选中 `monologue-highlights`，起止与 v3 基线一致；对谈选中 `livestream-highlights`，高光保留问答、跳过礼物感谢。
- 已知边界：单副本单 worker；取消粒度是阶段，合成阶段点取消也记 `cancelled`；SSE 每 0.5 秒读一次文件；Skill 只看开头 3 分钟选择，前后形式不同的视频会选偏；没有真实用户数据。
