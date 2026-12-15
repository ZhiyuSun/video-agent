# 第 6 周架构：切片 Agent 上线试用——评测、服务化与 Trace

> 快照：第 6 周结束时（2026-12-15）的架构。本文件不再随代码修改，后续变化写进新的阶段文件，见 [架构演进](README.md)。ASR、分块、检索、记忆的主体见 [week5.md](week5.md)。

一句话：**切片 Agent 变成了朋友能用的网页服务。上传先过准入、再进单 worker 队列；离线评测发现审片放行寒暄，用检查清单修掉；Trace 把一次运行串成 span 树，定位到分块重叠不够，改成按秒重叠。**

## 调用链

![第 6 周架构图](week6.svg)

实线是调用方向，虚线是落盘记录或埋点。配色沿用前几周：紫色为编排与服务，粉色为 Agent 决策，青色为运行时（Trace），蓝色为评测，橙色为记录。本周新增标「新」，改动标「改」。

<details>
<summary>Mermaid 源码</summary>

```mermaid
flowchart TD
    USR["朋友的浏览器<br/>static/index.html：邀请码 + 本人内容声明 + 上传<br/>每 3 秒轮询进度，video 标签播放"]

    subgraph SVC["新 · 切片服务（service/ · 腾讯云香港轻量 4C8G · systemd）"]
        direction TB
        ADM["admission.py · 准入<br/>邀请码 → 当日余量 → 流式收文件 ≤1 GB<br/>ffprobe ≤30 分钟 + format_whitelist<br/>全部通过才用 SQLite 原子扣次数"]
        API["app.py · FastAPI<br/>POST /runs → 202 + run_id<br/>GET /runs/{id} · GET /runs/{id}/clips/{name}"]
        WK["单 worker 队列（串行）<br/>queued → transcribing → highlighting → clipping → done / failed<br/>重启时未完成任务标 failed"]
        API --> ADM --> WK
    end

    USR --> API
    WK -.-> ST["status.json"]

    subgraph PIPE["切片流程（沿用第 5 周）"]
        direction TB
        TR["转写 · faster-whisper"]
        CHK["改 · 分块按秒重叠 ≥ 高光最长时长（90 秒）<br/>任何 ≤90 秒的话题必完整落进某一块"]
        HL["改 · 高光 v3<br/>排除开场介绍、频道宣传、求赞、结束语"]
        RV["改 · 审片 v3：先填 checks 再判决<br/>has_substance = 硬门槛（false 必 drop）<br/>首尾在话题边界 = 软门槛（只触发 adjust，轮次用完 boundary_fallback）<br/>窗口前后各 10 句"]
        RD["渲染 · ffmpeg"]
        TR --> CHK --> HL --> RV --> RD
    end

    WK --> TR

    subgraph OBS["新 · 可观测（runtime/trace.py · tools/trace_view.py）"]
        direction TB
        SP["with span(...)：ContextVar 传父子关系<br/>阶段 → 分块 / 候选 → model.call<br/>异常记 error 并原样抛出"]
        MC["call_traced：模型、token、费用、重试<br/>完整输入输出两层脱敏后另存"]
        SP --> MC
    end

    TR -.-> SP
    HL -.-> SP
    RV -.-> SP
    RD -.-> SP
    SP -.-> TJ["trace.jsonl · trace/&lt;span_id&gt;.json"]
    TJ --> TV["trace_view：终端树<br/>耗时、费用、失败节点"]

    subgraph EV["新 · 离线评测（evals/run_clip_eval.py）"]
        CE["时间 IoU ≥ 0.5 一对一贪心匹配<br/>P / R / 召回上限 + 水分区误切<br/>审片前后各算一遍"]
    end

    RD -.-> CJ["highlights.json · clip_review.json · clips.json"]
    CJ --> CE
    LB["本地银标（Claude 标注，未人工校准，不进仓库）"] --> CE

    classDef entry fill:#E5E7EB,stroke:#6B7280,color:#111827
    classDef orch fill:#EDE9FE,stroke:#7C3AED,color:#2E1065
    classDef agent fill:#FCE7F3,stroke:#DB2777,color:#500724
    classDef tk fill:#DBEAFE,stroke:#2563EB,color:#172554
    classDef runtime fill:#CCFBF1,stroke:#0D9488,color:#042F2E
    classDef record fill:#FFEDD5,stroke:#EA580C,color:#431407
    class USR,LB entry
    class ADM,API,WK,TR,CHK,RD orch
    class HL,RV agent
    class SP,MC,TV runtime
    class CE tk
    class ST,TJ,CJ record
    style SVC fill:#F8F5FF,stroke:#7C3AED,color:#4C1D95
    style PIPE fill:#FFF5FA,stroke:#DB2777,color:#831843
    style OBS fill:#F2FDFB,stroke:#0D9488,color:#134E4A
    style EV fill:#F5F9FF,stroke:#2563EB,color:#1E3A8A
```

</details>

## 入口

| 入口 | 命令 | 说明 |
| --- | --- | --- |
| 网页服务 | `uvicorn service.app:app --host 0.0.0.0 --port 8763 --env-file .env` | 朋友上传本人视频，轮询进度，播放下载 |
| 离线评测 | `python -m evals.run_clip_eval runs/<id> --labels <本地标注>` | 审片前后各一行 P / R / 召回上限 / 水分误切 |
| 查看 Trace | `python -m tools.trace_view runs/<id>` | 终端打印 span 树 |

## 各层职责（本周新增或改动）

| 层 | 模块 | 负责 | 不负责 |
| --- | --- | --- | --- |
| 服务 | `service/admission.py` | 邀请码、本人内容声明、1 GB 流式上限、ffprobe 30 分钟与容器白名单；全部通过才原子扣当日配额 | 处理视频 |
| 服务 | `service/app.py` | 202 + run_id、单 worker 串行跑现有流程、`status.json`、重启标 failed、切片下载（Range） | 自动续跑 |
| 前端 | `static/index.html` | 上传、每 3 秒轮询、播放下载；模型文本一律 textContent | SSE、上传进度 |
| Agent | `agent/clip_review.py`（v3） | 先填 checks 再判决；代码校验一致性；硬门槛 / 软门槛；`boundary_fallback` | 渲染 |
| 编排 | `pipeline/highlights.py` | 块间按秒重叠 ≥ 高光最长时长 | 判断高光 |
| 运行时 | `runtime/trace.py` | span 父子关系（ContextVar）、异常状态、模型调用的 token / 费用 / 重试、脱敏后的完整输入输出 | 远程上报 |
| 评测 | `evals/run_clip_eval.py` | 时间 IoU 一对一匹配、P / R / 召回上限、水分区误切、逐条偏差 | 标注本身 |

## 关键规则

**长任务异步化**：一次运行十几分钟，HTTP 只做准入并立即返回 run_id，后台单 worker 串行。转写吃满 CPU，并发只会都变慢。

**准入在花钱之前**：被拒的请求不进队列、不扣次数；扣次数是一条带条件的 UPSERT，并发不会超额。上传文件只允许常见视频容器，防止 ffmpeg 解析播放列表、concat 脚本读服务器文件。

**审片按检查清单判，门槛分硬软**：只问「能不能听懂」时，开场寒暄会被放行。改成先填三项检查（有无实质内容、开头在话题起点、结尾在话题终点），代码校验判决与检查一致。第一版三项全过才放行，成片从 5 条掉到 1 条；改为只有「无实质内容」必 drop，首尾问题只触发调整，轮次用完放行最后一个审过的切点。

**分块重叠按秒，不按句**：Trace 定位到一条切歪的片子：话题跨在块边界上，前块看不到结尾、后块看不到开头，因为 12 句重叠只有约 25 秒。改为重叠 ≥ 高光最长时长（90 秒），任何合法高光必完整落进某一块。

**Trace 自己写，不外发**：朋友视频的字幕不是本人内容，不发到第三方平台；自托管 Langfuse 需要 Postgres、ClickHouse、Redis，4C8G 还要跑转写，扛不住。span 概念与 OpenTelemetry / Langfuse 一致，以后可以导出。

**评测是银标，只做回归基线**：标注由 Claude 完成，未经人工校准，结论写「与 Claude 标注的一致率」。单视频、8 段、单次运行，指标波动大；拿到「审片放行寒暄」这一个真发现后就不再深挖。

## 一次运行留下什么（本周新增）

| 文件 | 内容 |
| --- | --- |
| `status.json` | 服务任务阶段、错误、切片列表 |
| `trace.jsonl`、`trace/<span_id>.json` | span 记录；模型调用的完整输入输出（脱敏） |
| `clip_eval.json` | 评测结果与逐条明细（本地） |

## 第 6 周做题顺序

| 题 | 内容 | PR |
| --- | --- | --- |
| 6-1 评测基线 | 时间 IoU、P / R、水分区误切 | #46 |
| 6-2 审片检查清单 | checks + 一致性校验、硬软门槛、高光排除水分 | #47 |
| 子 Agent（课程 5-1） | 评估后不拆：各块同质，拆开只是并发 | — |
| 6-3 切片服务 + 网页 | 准入、单 worker、轮询页面；部署腾讯云香港 | #48 |
| 6-4 可观测性 | 本地 Trace + 查看器；定位并修复分块重叠 | #49 |

## 结果与已知边界

- 评测基线（单视频 8 段银标）：审片前后 P 2/5、R 2/8（上限 5/8），各 1 条整条落在开场寒暄；审片 v3 后水分误切为 0。
- 服务部署在腾讯云香港轻量服务器，云上与本机效果一致；一段 2 分 21 秒原创视频出 3 条短片。
- 分块重叠改为 90 秒后，第 2 块从句 147–304 变为句 112–267，完整覆盖之前切歪的话题区间。一次运行 13 次模型调用约 $0.009。
- 已知边界：明文 HTTP、邀请码明文传输，只适合小范围试用；无上传进度；重启不续跑；Trace 只在本地，没有跨运行的汇总视图；评测标注未经人工校准，只有一条视频。
