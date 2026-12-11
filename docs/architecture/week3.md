# 第 3 周架构：能中断恢复、会审片返工

> 快照：第 3 周结束时（2026-12-11）的架构。本文件不再随代码修改，后续变化写进新的阶段文件，见 [架构演进](README.md)。分镜生成链路和工具运行层的主体没有结构变化，见 [week1.md](week1.md)、[week2.md](week2.md)。

一句话：**本周第一次让模型在流水线中间做决策（审片 → 返工某一镜），同时给它加了三道约束：LoopGuard 管循环怎么停，完成契约管什么才算完成，任务台账管付费调用中断后怎么接着查。**

## 调用链

![第 3 周架构图](week3.svg)

实线是调用方向，虚线是落盘记录。颜色在前两周基础上新增粉色表示 Agent 决策层：紫色为编排入口，粉色为 Agent 决策，蓝色为工具运行层，青色为外部能力适配，珊瑚色为外部服务和子进程，橙色为记录。

<details>
<summary>Mermaid 源码</summary>

```mermaid
flowchart TD
    VIDEO["pipeline/video.py · voice.py<br/>出图 → 配音（异步）<br/>--resubmit-unknown"]
    REVIEW["pipeline/review.py<br/>审片 → 返工 → 合成一次 → 完成记录<br/>--check 只校验哈希"]
    DIAG["pipeline/diagram.py<br/>--shot N：模型写 matplotlib 代码<br/>报错回喂，最多修 2 次"]
    VIDEO -->|"images/、audio/"| REVIEW
    DIAG -->|"替换 images/shot_NN.png"| REVIEW

    subgraph AG["Agent 决策层（agent/）"]
        direction TB
        LOOP["review.py · run_review<br/>每轮：收集证据 → 观察（文本 + 每镜图片）→ 模型决策<br/>pass（逐镜签字）或 redo（一镜一项）"]
        GUARD["loop_guard.py · LoopGuard（纯类）<br/>最多 4 轮；(动作, shot) 第 3 次在执行前拦<br/>stop_reason 只设一次"]
        CONTRACT["completion.py · verify<br/>签字齐全 + 代码收集的证据完整<br/>返回缺失项列表，非空即驳回"]
        LOOP --> GUARD
        LOOP --> CONTRACT
    end

    REVIEW --> LOOP
    REVIEW -->|"开始前：用原参数先查未完成的配音"| RT

    LOOP -->|"redo 放行后：ToolCall"| RT
    DIAG -->|"ToolCall"| RT

    subgraph TK["工具运行层（toolkit/）"]
        direction TB
        RT["runtime.py · invoke()<br/>快照、校验、付费闸门、审计<br/>resume_handler 优先：续查不占付费名额"]
        VT["voice_tasks.py · 每镜任务台账<br/>submitting → submitted(task_id) → succeeded / failed / unknown<br/>payload 与站点哈希防误用"]
        SB["sandbox.py · 最小执行边界<br/>python -I、临时目录、环境变量白名单<br/>超时杀进程组、只认 out.png"]
        RT --> VT
        RT --> SB
    end

    subgraph AD["外部能力适配（tools/）"]
        direction TB
        TTS["tts.py<br/>submit / query / download（TAR 解包）<br/>同步接口保留"]
        GW["runtime/gateway.py<br/>消息支持图片块<br/>带图只走声明支持视觉的路由"]
    end

    VT --> TTS
    LOOP --> GW
    TTS --> MINIMAX["MiniMax<br/>异步 T2A：提交 → 查询 → 下载"]
    GW --> DS["deepseek-flash<br/>文本 + 图片输入"]
    SB --> PY["Python 子进程<br/>matplotlib"]

    VT -.-> VTJ["voice_tasks.json<br/>每镜全部尝试，旧记录保留"]
    LOOP -.-> RJ["review.json<br/>逐轮决策、放行 / 拦截、执行结果<br/>recoveries、停止原因"]
    LOOP -.-> RSB["storyboard.reviewed.json<br/>只含执行成功的返工，原分镜不动"]
    CONTRACT -.-> CJ["completion.json<br/>每镜图、音、旁白哈希 + 成片哈希"]

    classDef entry fill:#E5E7EB,stroke:#6B7280,color:#111827
    classDef orch fill:#EDE9FE,stroke:#7C3AED,color:#2E1065
    classDef agent fill:#FCE7F3,stroke:#DB2777,color:#500724
    classDef tk fill:#DBEAFE,stroke:#2563EB,color:#172554
    classDef runtime fill:#CCFBF1,stroke:#0D9488,color:#042F2E
    classDef model fill:#FFE4DE,stroke:#E8604C,color:#4A1209
    classDef record fill:#FFEDD5,stroke:#EA580C,color:#431407
    class VIDEO,REVIEW,DIAG orch
    class LOOP,GUARD,CONTRACT agent
    class RT,VT,SB tk
    class TTS,GW runtime
    class MINIMAX,DS,PY model
    class VTJ,RJ,RSB,CJ record
    style AG fill:#FFF5FA,stroke:#DB2777,color:#831843
    style TK fill:#F5F9FF,stroke:#2563EB,color:#1E3A8A
    style AD fill:#F2FDFB,stroke:#0D9488,color:#134E4A
```

</details>

## 各层职责（本周变化）

| 层 | 模块 | 负责 | 不负责 |
| --- | --- | --- | --- |
| 编排 | `pipeline/review.py` | 审片前用原参数恢复未完成的配音；跑审片循环；用最后一版可用素材合成一次；写完成记录；`--check` | 判断内容好坏 |
| 编排 | `pipeline/diagram.py` | 让模型为指定镜头写绘图代码，报错回喂最多修 2 次 | 执行代码 |
| Agent 决策 | `agent/review.py` | 组装观察（文本 + 每镜图片 + 返工历史），校验模型决策，把成功的返工应用到修订稿 | 执行工具、落盘 |
| Agent 决策 | `agent/loop_guard.py` | 轮数上限、动作指纹去重、停止原因 | 任何 IO |
| Agent 决策 | `agent/completion.py` | 签字和证据的契约校验，返回缺失项列表 | 收集证据（由 `pipeline/completion.py` 读文件计算） |
| 工具运行层 | `toolkit/voice_tasks.py` | 每镜异步配音任务台账、恢复查询、过期补交 | 供应商协议 |
| 工具运行层 | `toolkit/sandbox.py` | 子进程最小执行边界和 PNG 产物校验 | 真正的系统级隔离 |
| 外部适配 | `tools/tts.py`、`runtime/gateway.py` | 异步 T2A 三步与 TAR 解包；图片消息块与视觉路由 | 业务规则 |

## 关键规则

**付费任务的中断恢复（3-3）**

| 中断位置 | 台账状态 | 重开后 |
| --- | --- | --- |
| 已发请求、还没拿到 task_id | submitting → unknown | 不自动重提，要操作员核实账单后加 `--resubmit-unknown`（MiniMax 没有幂等键） |
| 有 task_id、还没下载 | submitted | 只查询和下载，审计理由 `resume_existing_task`，不占付费名额 |
| 音频已写入、台账未标成功 | submitted | 再查询、下载一次，不收费 |
| 远端过期 | failed(voice_task_expired) | 旧记录保留，自动补交一次，仍走付费闸门 |

**判断交给模型，确定的事交给代码**：审片开始前，代码用原参数查询上次没结果的配音返工，不经过模型、不计轮数；某镜还有未决任务时，模型对这镜的返工直接被拒（`VOICE_TASK_PENDING`）。

**LoopGuard（3-1）**：最多 4 轮；指纹是 `(动作, shot)`，不含文本，防止模型换个说法绕过；第 3 次在 `runtime.invoke` 之前拦下；停止原因 passed / max_rounds / repeated_action / model_error / approval_required 只设一次。不合法决策、越界、超字数都消耗一轮。

**完成契约（3-2，含 3-5 证据绑定）**：pass 必须逐镜 `ok:true` 签字并写实际所见；证据（原图、音频、旁白哈希和实测时长）由代码收集；缺项则驳回、回喂、计轮。合成后再复核一次才写 `completion.json`；任何素材或成片变化，`--check` 都会列出来。

**执行边界（3-4 瘦身版）**：模型写的代码在 `python -I` 子进程、全新临时目录里运行，环境变量只有 `PATH` 和 `MPLBACKEND`，20 秒超时杀进程组；只认 `out.png`，由宿主校验后写入 `images/`。这是教学级隔离，子进程仍有宿主账号的文件和网络权限。

## 一次运行留下什么（本周新增）

| 文件 | 写入时机 | 用途 |
| --- | --- | --- |
| `voice_tasks.json` | 提交前、拿到 task_id、结束 | 每镜全部配音尝试，恢复依据 |
| `review.json` | 每轮结束 | 决策、放行或拦截、执行结果、recoveries、停止原因；历次审片归档在 `previous_reviews` |
| `storyboard.reviewed.json` | 返工成功后 | 修订后的分镜，原 `storyboard.json` 不动 |
| `completion.json` | 契约通过且合成成功 | 每镜证据哈希和成片哈希 |
| `diagram_tools.json`、`sandbox/` | 绘制示意图时 | 示意图工具快照；每次执行的临时目录（结束即删） |

## 第 3 周做题顺序

| 题 | 内容 | PR |
| --- | --- | --- |
| 3-3 | 异步配音、任务台账、重开续查（对照 W07 1-6 四种中断位置） | #27 |
| 3-1 | 审片 → 返工循环、LoopGuard、恢复交给代码 | #28 |
| 3-2 + 3-5 | 看图审片、逐镜签字、完成契约、证据绑定产物 | #29 |
| 3-4 瘦身版 | 模型写 matplotlib 画示意图、最小执行边界 | #30 |

## 已知边界

- LoopGuard 的轮数按单次运行计，续跑会重新给 4 轮；付费额度是持久的，成本仍有上限。
- 签字只记录模型的结论：真跑中出现过 note 写了偏差却仍签 ok 的情况。契约保证完整和绑定，不保证判断正确。
- 示意图子进程没有系统级隔离；审片若对示意图镜头提出 rewrite_visual，会调 AI 出图覆盖它。
- 第 3 周结束时的复盘：基础设施已经远超成片本身（仍是 3 镜、9 秒）。第 4 周起改为「质量问题驱动」，先做展示级成片。
