# evals

用与 CLI 相同的模型配置，从仓库根目录运行：

```bash
python -m evals.run_eval --repeat 3 --thinking disabled
```

`cases.json` 定义 20 秒自行车、8 秒露珠和 36 秒水循环三道题，分别设置最低旁白填充率。填充率是旁白字符总数（含标点）除以 `schemas.max_narration_chars(目标秒数)`。这项检查在生成结束后评分，低于阈值不会再触发修复。

评测与 CLI 共用 `runtime/storyboard_run.py`，由它统一调用模型、执行校验和修复、计时并写入运行产物。每次试验写入 `runs/<时间戳>/`，批次汇总写入 `runs/eval-<时间戳>/summary.json`，其中有每次试验的原始状态、修复轮数、各轮错误码、旁白填充检查结果和运行目录。

批次记录配置的主模型 `model` 和 `prompt_version`。没有试验记录或批内字段值不一致时，对应的批次字段为 `null`。每次试验还记录 `served_model`（最后一轮实际回答的模型）和 `round_served_models`（按轮记录实际回答的模型，调用失败时该轮为 `null`）。汇总通过率按用例统计，启用备用路由时可能包含多个模型的结果，可按试验里的实际模型核对。`prompt_fingerprint` 覆盖渲染后的首轮消息，排查模板变化时应比较相同输入的试验。

批次与每次试验的 `cost` 都拆分总计、首轮和修复轮，并记录已知费用（美元）与未知费用调用数。批次的 `cost_per_pass_usd` 用整个批次的总费用除以通过数，分子包括未通过试验的费用。批次含未知费用时，该字段为 `null`，仍可用 `cost_per_pass_lower_bound_usd` 查看已知费用除以通过数的下限，并用 `cost.total.unknown_cost_calls` 查看未知调用数。通过数为零时，两个每次通过成本字段均为 `null`。

- `success` 且填充率达标计为通过。首轮通过还要求修复轮数为 0。
- 首轮过校验（`first_round_validated`）只要求首次分镜通过业务校验，填充率单独评分。
- `repair_exhausted` 或填充率未达标计为不通过。
- `model_call_failed` 或整次生成预算耗尽（`timeout`）单独计为执行失败，从通过率、首轮通过率、首轮过校验率及平均修复轮数的分母中排除。没有可评分试验时，平均修复轮数显示为 `—`，在 JSON 中保存为 `null`。

终端每题打印一行汇总。修复轮数是首次调用后的 Agent 调用次数，传输重试次数见每次试验的 `run.json`。评测正常跑完即退出 0。

遇到 `config_missing`、`config_invalid`、`authentication` 或 `insufficient_balance` 时，保留触发错误的试验和之前的记录，在汇总中写入 `completed: false` 和 `abort_code`，并退出 1。`overloaded`、`timeout` 等调用错误在传输重试结束后计一次执行失败，评测继续。意外异常会中止，汇总保留已完成的试验。
