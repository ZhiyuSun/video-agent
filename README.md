# video-agent

输入一个主题，自动生成带配音的短视频（MP4）。

流程：主题 → LLM 生成结构化分镜 → 校验/修复 → 每镜配图（Ken Burns 推拉）+ TTS 配音 → 烧录字幕 → 合成 MP4。

## 目录

| 路径 | 职责 |
| --- | --- |
| `agent/` | 规划与决策：分镜生成、校验失败后的修复循环 |
| `runtime/` | 模型调用、重试、日志、每次 run 的记录 |
| `tools/` | 外部能力：TTS、图片生成、ffmpeg 合成 |
| `schemas.py` | 结构化输出的数据契约（Pydantic） |
| `docs/design/` | 设计说明与取舍记录 |
| `tests/` | 使用固定样例的本地单元测试与分镜自检 |
| `evals/` | 真实模型输出的质量评测 |
| `runs/` | 每次运行的产物，不入库 |
| `cli.py` | 命令行入口 |

## 配置

LLM 走 OpenAI 兼容接口，通过环境变量配置：

```bash
export LLM_BASE_URL=...
export LLM_API_KEY=...
export LLM_MODEL=...
```

## 状态

学习项目，按天推进。当前：Day 2，结构化输出（分镜 schema 与校验）。
