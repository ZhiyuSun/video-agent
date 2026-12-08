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

DeepSeek 沿用默认思考模式和文本输出，由 agent 校验分镜 JSON 和旁白时长。

```bash
python cli.py "为什么自行车骑起来不会倒？" --seconds 20
```

每次分镜生成都会在 `runs/<时间戳>/run.json` 记录结果、主题、目标时长、模型、UTC 开始时间、总耗时及按轮次排列的模型调用耗时。耗时单位为秒，失败的模型调用也计入轮数。

- `success` 写入 `storyboard.json`。
- `repair_exhausted` 或 `model_call_failed` 写入 `attempts.json` 和错误类型，并退出 1。`attempts.json` 保留截至失败前已完成的校验失败记录。

## 状态

学习项目，按天推进。当前：Day 3，接入真实模型与分镜 CLI。
