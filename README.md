# video-agent

输入一个主题，自动生成带配音的短视频（MP4）。

流程：主题 → LLM 生成结构化分镜 → 校验/修复 → 每镜配图（Ken Burns 推拉）+ TTS 配音 → 烧录字幕 → 合成 MP4。

## 目录

| 路径 | 职责 |
| --- | --- |
| `agent/` | 规划与决策：分镜生成、校验失败后的修复循环 |
| `runtime/` | 模型调用、重试、日志、每次 run 的记录 |
| `llm_types.py` | Agent 与 runtime 共用的模型调用契约 |
| `tools/` | 外部能力：TTS、图片生成、ffmpeg 合成 |
| `schemas.py` | 结构化输出的数据契约（Pydantic） |
| `prompts/storyboard/` | 首轮分镜提示词的版本化模板 |
| `docs/design/` | 设计说明与取舍记录 |
| `tests/` | 使用固定样例的本地单元测试与分镜自检 |
| `evals/` | 真实模型输出的质量评测 |
| `runs/` | 每次运行的产物，不入库 |
| `cli.py` | 命令行入口 |

## 配置

安装依赖：

```bash
python -m pip install -r requirements.txt
```

LLM 走 OpenAI 兼容接口，通过环境变量配置：

```bash
export LLM_BASE_URL=...
export LLM_API_KEY=...
export LLM_MODEL=...
```

也可以将这三个变量写进本地 `.env`，用 `set -a; . ./.env; set +a` 导入当前 shell。以 DeepSeek 为例，`LLM_BASE_URL` 为 `https://api.deepseek.com`，`LLM_MODEL` 为 `deepseek-flash`。

DeepSeek 默认沿用服务端的思考设置。如需指定，可以加 `--thinking enabled` 或 `--thinking disabled`。输出由 agent 校验分镜 JSON 和旁白时长。

```bash
python cli.py "为什么自行车骑起来不会倒？" --seconds 20
```

每次分镜生成都会在 `runs/<时间戳>/run.json` 记录结果、主题、目标时长、模型、思考请求参数、UTC 开始时间、总耗时及按轮次排列的模型调用耗时。`request_parameters.thinking` 为 `null` 表示请求沿用服务端默认设置。耗时单位为秒，失败的模型调用也计入轮数。

`round_transport` 与 `round_durations_seconds` 按轮对应，记录该轮的 `attempt_count`、按尝试顺序排列的 `error_codes`（`null` 代表成功）和累计等待秒数 `wait_seconds`。发送前发现配置有误时，传输尝试数为 0。

每轮最多发起 3 次传输尝试，重试窗口为 60 秒，单次等待最多 8 秒。服务端通过 `Retry-After` 或 `retry-after-ms` 指定等待时长时，按该时长等待。如果它超过单次等待上限，或等完已没有剩余时间，直接抛出原错误。内容修复轮数独立计算。SDK 保持 `max_retries=0`，由 runtime 统一控制重试，避免嵌套重试放大实际请求次数并使运行记录漏计。

`prompt_version` 取首轮分镜模板去掉扩展名后的文件名（如 `v1`）。`prompt_fingerprint` 是首轮 system 和 user 消息按顺序序列化为紧凑 UTF-8 JSON 后的 SHA-256 十六进制值。

每次运行都写入 `attempts.json`，保留各轮的校验失败记录。首轮通过时是空数组。

- `success` 额外写入 `storyboard.json`。
- `repair_exhausted` 在 `run.json` 记录最后一轮的错误码，并退出 1。
- `model_call_failed` 在 `run.json` 的 `error_type` 记录最终错误码，如 `authentication` 或 `overloaded`，并退出 1。

## 重复评测

`python -m evals.run_eval --repeat 3 --thinking disabled` 对三个主题各运行三次，打印每题的通过数、首轮通过数、平均修复轮数和执行失败数。用例、评分口径和落盘路径见 [评测说明](evals/README.md)。

## 状态

学习项目，按天推进。当前：Day 3，接入真实模型与分镜 CLI。
