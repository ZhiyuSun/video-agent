# evals

用与 CLI 相同的模型配置，从仓库根目录运行：

```bash
python -m evals.run_eval --repeat 3 --thinking disabled
```

`cases.json` 定义 20 秒自行车、8 秒露珠和 36 秒水循环三道题，分别设置最低旁白填充率。填充率是旁白字符总数（含标点）除以 `schemas.max_narration_chars(目标秒数)`。这项检查在生成结束后评分，低于阈值不会再触发修复。

评测与 CLI 共用 `runtime/storyboard_run.py`，由它统一调用模型、执行校验和修复、计时并写入运行产物。每次试验写入 `runs/<时间戳>/`，批次汇总写入 `runs/eval-<时间戳>/summary.json`，其中有每次试验的原始状态、修复轮数、各轮错误码、旁白填充检查结果和运行目录。

- `success` 且填充率达标计为通过。首轮通过还要求修复轮数为 0。
- `repair_exhausted` 或填充率未达标计为不通过。
- `model_call_failed` 单独计为执行失败，不进入通过率、首轮通过率或平均修复轮数的分母。没有可评分试验时，平均修复轮数显示为 `—`，在 JSON 中保存为 `null`。

终端每题打印一行汇总。修复轮数是首次调用后的 Agent 调用次数，传输重试次数见每次试验的 `run.json`。评测正常跑完即退出 0。遇到预期外异常会中止并沿用原异常，部分汇总保留已完成的试验并标记 `completed: false`，避免把程序错误计为模型效果。
