# 分镜的结构化输出：校验与修复

LLM 输出的分镜 JSON 不可信。本文记录 video-agent 怎样校验它、怎样让模型修复，以及每个取舍的理由。

代码：`schemas.py`、`agent/validation.py`、`agent/repair.py`、`agent/generation.py`；测试：`tests/`。

## 流程

```
主题 + 目标时长
  → 检查调用方参数（target_seconds 非法直接抛 TypeError，不调用模型）
  → call_model(messages)
  → 剥离外层 ``` / ```json 围栏（仅当整条回复恰好是一个代码块）
  → Storyboard.model_validate_json(raw, context={"target_seconds": ...})
      ├─ 通过 → 返回 Storyboard
      └─ ValidationError → issues [{path, code, message}]
            → 回填 assistant 原输出（截断）+ 修复指令 → 下一轮
            → 超过 max_repairs → StoryboardGenerationError（带每轮记录）
```

## 三层校验

| 层 | 规则 | 实现 |
| --- | --- | --- |
| 语法 | 必须是合法 JSON | `model_validate_json`，错误路径记为 `$` |
| 字段 | `shot`、`seconds`、`total_seconds` 为严格整数。文本字段去空白后非空，`style` 为必填的全片画风。`shots` 至少一镜，`extra="forbid"` | Pydantic `Field` / `StringConstraints` / `ConfigDict` |
| 业务 | 各镜秒数之和等于声明时长和目标时长。每镜按 `MAX_NARRATION_RATE` 计算字符上限，含标点。镜头编号从 1 连续。 | `model_validator(mode="after")` 一次收集全部业务错误 |

字段层有错时，业务校验不执行。在坏数据上跑业务规则会产生连锁假错误（例如 `seconds=0` 导致除零，一镜秒数错又引出总时长不符），所以选择分层短路，代价是可能多一轮修复。

## 关键决策

**目标时长由外部注入。** 通过 validation context 传入，不信任模型自报的 `total_seconds`。缺失或非法时不回退到默认值。

**区分模型的错和调用方的错。** 模型输出问题 → `ValidationError`，回喂模型修复。调用方配置问题 → `TypeError`，直接失败。调用方参数在函数入口检查，不依赖 schema 内部的执行顺序（JSON 解析失败时 validator 根本不会运行）。

**确定性问题不交给模型。** 整条回复恰好是一个 ```` ```json ```` 或 ```` ``` ```` 代码块时，用代码剥掉围栏，省一轮修复。夹带解释、多个代码块、其他语言标记的回复仍按原样校验，交给模型修。

**错误结构化回喂。** 每条错误是 `{path, code, message}`，path 用点分字符串（`shots.0.narration`），对模型可读。不带原始 input 和文档 URL，避免回显大段内容。

**回填和留存都有上限。** 回填给模型的输出 ≤ 2000 字符，失败记录预览 ≤ 500 字符，都保留头尾、中间标记省略；错误最多 8 条，每条 path/message ≤ 200 字符，超出时告诉模型“仅列出前 N 条”。否则一次异常长输出就会在下一轮撑爆上下文窗口（以 API 错误而不是校验错误的形式逃出循环），并在每轮重复计费。校验本身始终使用完整输出。

**模型调用可注入。** `call_model(messages) -> str` 作为参数传入，测试用假模型覆盖：首次成功、修复后成功、耗尽重试、`max_repairs=0`、非法目标时长不调用模型、超长输出截断。

## 待定

- 网络超时、429 等传输层错误的重试放在 `runtime/`，与语义修复重试分开计预算。
- 服务商支持 `response_format`（JSON mode / json_schema）时，修复循环还剩哪些价值。
