# 第 1 周架构：分镜生成链路

> 快照：第 1 周结束时（2026-12-09）的架构。本文件不再随代码修改，后续变化写进新的阶段文件，见 [架构演进](README.md)。

本文说明一次分镜生成从入口到模型、再到落盘记录的完整链路。细节以代码为准，字段含义见 [README](../../README.md)，校验与修复的取舍见 [结构化输出设计](../design/structured-output.md)。

一句话：**Agent 层负责“结果对不对”，runtime 负责“调用稳不稳、花了多少、过程可查”。**

## 调用链

![第 1 周架构图](week1.svg)

实线是调用方向，虚线是旁路记录。颜色：灰色为入口，紫色为编排，蓝色为 Agent 层，青色为 runtime 层，珊瑚色为模型，橙色为记录与计价。`retry.py` 包在 `llm.py` 的单次请求外面，由 `llm.py` 调用，图中画在它下方。

<details>
<summary>Mermaid 源码</summary>

```mermaid
flowchart TD
    CLI["cli.py<br/>单次生成"] --> RUN
    EVAL["evals/run_eval.py<br/>三主题 × N 次评测"] --> RUN
    RUN["runtime/storyboard_run.py<br/>共用编排入口 run_storyboard()"]

    RUN -->|"注入 timed_call 和轮次回调"| GEN

    subgraph AGENT["Agent 层（agent/）"]
        direction TB
        PROMPT["storyboard_prompt.py<br/>渲染 prompts/storyboard/v1.j2<br/>代码算字数预算，记版本和指纹"]
        GEN["generation.py<br/>生成 → 校验 → 修复，最多修复 2 轮"]
        VAL["validation.py + schemas.py<br/>三层校验：JSON → 字段 → 业务"]
        REP["repair.py<br/>把校验错误整理成修复指令<br/>如“最多 X 字，需删 Y 字”"]
        PROMPT --> GEN
        GEN --> VAL
        VAL -->|"未通过"| REP
        REP -->|"回填上一轮输出 + 修复指令"| GEN
    end

    GEN -->|"每轮一次模型调用"| GW

    subgraph RT["Runtime 层（runtime/）"]
        direction TB
        GW["gateway.py<br/>主备路由，按错误码查表决定是否切备用<br/>主备共用 60 秒截止时间"]
        LLM["llm.py<br/>OpenAI 兼容客户端，SDK max_retries=0<br/>返回正文、实际模型、usage"]
        RETRY["retry.py<br/>每路最多 3 次、单次等待 ≤ 8 秒<br/>尊重 Retry-After"]
        GW --> LLM
        LLM --> RETRY
    end

    RETRY --> PRIMARY["主模型<br/>LLM_MODEL（如 DeepSeek）"]
    RETRY -.->|"可切换的错误且仍有剩余时间"| FALLBACK["备用模型<br/>LLM_FALLBACK_MODEL"]

    LLM -.->|"每次请求估算费用"| PRICE["pricing.py<br/>按请求模型和 UTC 时段计价<br/>缺用量或价格记 null"]

    RUN -.-> EVENTS["runs/#lt;run_id#gt;/events.jsonl<br/>边跑边追加的阶段事件"]
    RUN -.-> RECORDS["runs/#lt;run_id#gt;/run.json<br/>attempts.json、storyboard.json<br/>结果、每轮耗时、传输记录、成本"]
    EVAL -.-> SUMMARY["runs/eval-#lt;时间戳#gt;/summary.json<br/>通过数、首轮通过、修复轮数<br/>模型、prompt 版本、每次通过成本"]
    classDef entry fill:#E5E7EB,stroke:#6B7280,color:#111827
    classDef orch fill:#EDE9FE,stroke:#7C3AED,color:#2E1065
    classDef agent fill:#DBEAFE,stroke:#2563EB,color:#172554
    classDef runtime fill:#CCFBF1,stroke:#0D9488,color:#042F2E
    classDef model fill:#FFE4DE,stroke:#E8604C,color:#4A1209
    classDef record fill:#FFEDD5,stroke:#EA580C,color:#431407
    class CLI,EVAL entry
    class RUN orch
    class PROMPT,GEN,VAL,REP agent
    class GW,LLM,RETRY runtime
    class PRIMARY,FALLBACK model
    class EVENTS,RECORDS,SUMMARY,PRICE record
    style AGENT fill:#F5F9FF,stroke:#2563EB,color:#1E3A8A
    style RT fill:#F2FDFB,stroke:#0D9488,color:#134E4A
```

</details>

## 各层职责

| 层 | 模块 | 负责 | 不负责 |
| --- | --- | --- | --- |
| 入口 | `cli.py`、`evals/run_eval.py` | 解析参数；评测按用例重复运行、算旁白填充率、汇总 | 生成和调用细节 |
| 编排 | `runtime/storyboard_run.py` | 创建 `runs/<run_id>/`；把网关包成计时的 `timed_call` 交给 Agent；通过轮次回调写事件；汇总耗时、用量和成本并落盘 | 判断输出对错 |
| Agent | `agent/` | 首轮 prompt、三层校验、带具体错误的修复循环 | 重试、切模型、计价 |
| 网关 | `runtime/gateway.py` | 一个逻辑模型对应多条路由；按错误码决定是否切换 | 单路由内的重试 |
| 单路由调用 | `runtime/llm.py`、`runtime/retry.py` | 错误分类、有界重试、读取实际模型和 usage | 内容是否合格 |
| 契约 | `llm_types.py` | `Message`、`ModelCall`、`ModelCallError` 和错误码 `Literal` | — |

Agent 只依赖 `llm_types.py` 里的调用契约，不依赖网关。测试可以直接传入假的模型函数。

## 关键规则

**三层校验**（`schemas.py`、`agent/validation.py`）

1. 语法：必须是合法 JSON，整条回复恰好是一个代码块时先剥围栏。
2. 字段：类型、非空、`extra="forbid"`。字段层有错时不跑业务层，避免连锁假错误。
3. 业务：各镜秒数之和等于目标时长；每镜旁白不超过 4.5 字/秒；镜头编号连续。

旁白填充率（不低于上限的 60%）是评测指标，在 `evals/run_eval.py` 里计算，不属于 Agent 校验。

**两种“再试一次”分开计数**

- 传输重试（runtime）：同一请求因限流、过载、超时、网络等暂时性错误再发一次，每路由最多 3 次。
- 内容修复（Agent）：模型回答了，但没通过校验，带着错误再问一轮，最多 2 轮。

一次修复轮内部仍可能发生多次传输重试和主备切换，`run.json` 的 `round_transport` 按轮记录。

**切换备用模型**（`runtime/gateway.py`）

- 可以切：`rate_limited`、`overloaded`、`timeout`、`network`、`invalid_response`。
- 不切：配置、认证、余额、请求参数、截断、未知错误。换模型解决不了，或者需要人处理。
- 主备共用一轮 60 秒截止时间，备用只用剩余时间。截止后在途请求若成功返回，正文仍交给 Agent 校验。
- 主备都失败时上抛最后一条路由的原始错误；配置和账户类错误会让评测中止整批。

## 一次运行留下什么

| 文件 | 写入时机 | 用途 |
| --- | --- | --- |
| `events.jsonl` | 运行开始即创建，每个阶段追加并刷新 | 进程中途被杀也能看到跑到哪一步 |
| `run.json` | 运行结束 | 状态、模型与实际回答模型、prompt 版本与指纹、每轮耗时、传输尝试、用量、成本（总计 / 首轮 / 修复轮） |
| `attempts.json` | 运行结束 | 每轮没通过校验的输出预览和错误码 |
| `storyboard.json` | 仅成功时 | 最终分镜 |
| `summary.json`（评测） | 评测结束或中止时 | 按用例统计通过率、首轮通过率、平均修复轮数、执行失败数，以及每次通过的成本 |

## 第 1 周做题顺序

| 题 | 内容 | 落到哪里 |
| --- | --- | --- |
| 1-5 | 结构化输出：schema、三层校验、修复循环 | `schemas.py`、`agent/` |
| 接真模型 | OpenAI 兼容客户端、run 记录 | `runtime/llm.py`、`cli.py`、`run.json` |
| 1-4 | 版本化 prompt、代码算字数预算、指纹 | `prompts/storyboard/v1.j2`、`agent/storyboard_prompt.py` |
| 1-2 | 错误分类、有界重试、Retry-After | `llm_types.py`、`runtime/retry.py` |
| 1-1 | 三主题重复评测，CLI 与评测共用编排入口 | `evals/`、`runtime/storyboard_run.py` |
| 1-6/7 | 主备网关、token 用量与成本 | `runtime/gateway.py`、`runtime/pricing.py` |
| 1-3 | 阶段事件日志 | `runtime/events.py`、`events.jsonl` |

## 已知边界

- 单次 HTTP 请求没有硬时限：读取超时只约束两块数据之间的间隔，DeepSeek 排队时会持续发送保活空行。整次调用的硬时限和取消计划在 2-5 实现。
- 事件只记录到轮次粒度，传输层的重试和切换细节目前只在 `run.json` 里。
- 计价未校正中国法定节假日。
