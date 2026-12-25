# video-agent

输入一个主题，自动生成带配音的短视频（MP4）。

流程：主题 → LLM 生成结构化分镜 → 校验/修复 → 每镜配图（Ken Burns 推拉）+ TTS 配音 → 烧录字幕 → 合成 MP4。

项目现在的全貌（三个场景、共用底座、两处模型决策循环）见 [最新架构图](docs/architecture/week8-final.md)，各阶段的演进见 [架构演进](docs/architecture/README.md)，每个阶段一份快照。

## 代码渲染知识讲解动画

<img src="docs/examples/knowledge-animation-review/preview.gif" alt="冰为什么浮在水上：代码动画前 8 秒预览" width="560">

完整成片（22 秒，带配音和字幕）：[knowledge-animation.mp4](docs/examples/knowledge-animation-review/knowledge-animation.mp4)，审片记录：[animation-review.json](docs/examples/knowledge-animation-review/animation-review.json)。

画面不再逐镜出图，而是让模型写一个纯函数 `render(t)`：规划层按每条视频的题材生成配色、字体类型和视觉风格，宿主校验并固定本片主题，代码、审片和最终渲染共用。主题及 SHA-256 保存在 `animation-storyboard.json` 和 Trace 中。流程是配音时间轴 → 主题与逐句分镜 → 函数体 → 离线沙箱校验 → 只看图的独立审片 → 决策 Agent 选择改代码、改分镜或接受版本（最多 3 次修改）→ 合成选定版本。已有配音的 run 上运行：

```bash
python -m render.animation runs/<run_id> --lines 4 --thinking disabled
```

和直接在 Claude Code 里用动画 skill 的区别：

- **无人值守**：不需要人坐在旁边看草稿，校验和审片代替人工确认，返工有上限，最后一定交付并如实记录未达标项。
- **模型代码当不可信输入**：静态检查、SVG 白名单、文字预算、冷热跳一致和死画面校验，代码在断网的 Worker 里执行；画面按配音的句级时间戳对齐，全程写进 Trace。
- **便宜模型可用**：示例由 DeepSeek Flash 写代码并审片。

返工决策与整体架构见 [最新架构快照](docs/architecture/week8-final.md)，渲染、校验和审片细节见 [第 8 周快照](docs/architecture/week8.md)。思路参考 [AzenYes/leaderai-media-toolkit 的 lead-knowledge-animation](https://github.com/AzenYes/leaderai-media-toolkit/tree/main/skills/lead-knowledge-animation)（MIT），借鉴了其工程契约、逐句分镜、信息预算和审片包的做法。原有的逐镜出图链路仍保留，作为备选渲染器。

## 一键启动

准备好 Docker 和 Compose。复制模板后，先填写 `.env` 里的 `LLM_*` 主路由配置和
`CLIP_INVITE_CODES`，再启动服务。主题成片还需要对应站点的 `MINIMAX_API_KEY` 和
`MINIMAX_BASE_URL`。
知识动画还需要在 `.env` 中设置 `LLM_SUPPORTS_VISION=1`。

```bash
git clone https://github.com/ZhiyuSun/video-agent.git && cd video-agent
cp .env.example .env
docker compose up -d
```

打开 <http://localhost:8763/>，上传视频并填写邀请码。首次使用时会下载模型权重和 tokenizer，
重建容器会复用 `cache/` 下的文件。上传、切片和任务状态保存在 `runs/`，频道偏好保存在
`memory/channels/`。更新代码后，用 `docker compose up -d --build` 重建镜像。
构建环境访问 PyPI 较慢时，可先运行
`docker compose build --build-arg PIP_INDEX_URL=https://mirrors.cloud.tencent.com/pypi/simple/`。
Chromium 官方 CDN 下载缓慢时，构建可通过 `--build-arg PLAYWRIGHT_DOWNLOAD_HOST=<镜像地址>` 指定可访问的 Playwright 下载镜像，仍由同一版本的 Playwright 安装所需浏览器。
如果部署机已预置 Whisper 权重且无法访问 Hugging Face，可在 `.env` 中设置
`HF_HUB_OFFLINE=1`，让服务直接使用本地缓存。

镜像内 Chrome 和服务使用非 root 用户运行。首次部署前确保三个挂载目录可由该用户读写；
默认 UID/GID 为 1000，macOS 或不同 UID 的 Linux 用户请在 `.env` 设置 `APP_UID`、`APP_GID`
为本机 `id -u`、`id -g`，再构建镜像。旧版由 root 写入的文件也需要调整为该用户可读写。
动画默认 `ANIMATION_CHROMIUM_SANDBOX=1`，启动失败会明确报错。若容器环境无法开启 Chromium
原生沙箱，可在确认后显式设置 `ANIMATION_CHROMIUM_SANDBOX=0` 并重建容器；此时依靠
独立 Worker、CSP、断网、SVG 白名单及单帧超时约束，隔离能力低于开启 Chromium 沙箱的情况。

主题成片使用同一个镜像。把第一条命令打印的 `storyboard.json` 所在目录传给第二条命令。

```bash
docker compose run --rm app python cli.py "自行车为什么不会倒？用简单的短句解释骑行时的转向和平衡。" --seconds 50 --thinking enabled
docker compose run --rm app python -m pipeline.video runs/<id>
```

生成的 `final.mp4` 在宿主机的对应 run 目录。网页使用单进程服务，同一个 `runs/` 目录只允许
一个服务进程，部署时保持单副本。端口只绑定本机，已有反向代理可继续转发到
`127.0.0.1:8763`。Compose 停止容器默认给 10 秒退出时间，未完成的任务会在下次启动时标记失败。

网页选择「知识动画」即可提交 15–40 秒的主题，也可用同一个镜像运行：

```bash
docker compose run --rm app python -m pipeline.animation "杠杆为什么能省力？" --seconds 30 --sync-voice
```

知识动画共享邀请码配额和串行 worker。阶段为分镜、配音、代码生成、审片、渲染；只配音，
全片最多八句，所有候选均只抽帧校验和审片，选定版本后只全量渲染一次。

## 长视频转写

```bash
python -m pip install -r requirements-asr.txt
python clip_cli.py "/path/to/video.mp4" --model base --language zh
```

转写依赖项目的基础 Python 包及 PATH 中的 FFmpeg、ffprobe。首次使用某个模型时会下载权重，音视频转写在本机执行。
`clip_cli.py` 先检查视频和音频流，再在 `runs/clip-…/` 写入 16 kHz 单声道 WAV。
`transcript.json` 记录音频哈希、模型、语言，以及每条字幕的 ID、文本、起止时间，时间单位是秒。
中文（`zh`）的交付字幕统一转为简体，音频哈希、字幕编号和时间戳保持原值。

重跑同一文件、模型和语言会进入同一个 run。程序逐条追加断点，从最后一条完整字幕的结束时间继续识别。
成功转写按音频哈希、模型和语言缓存在 `cache/transcript/`。命中时写入 `asr.cache_hit` 事件，直接复用结果。

## 长视频高光候选

转写完成并配置 LLM 后，传入已有的 run 目录。

```bash
python -m pipeline.highlights runs/clip-… --thinking disabled
```

分块前，模型用 Skill 目录和开头约三分钟的字幕选择一份剪辑方法。程序只加载选中的 `skills/<名称>/SKILL.md` 正文，并用于本次所有分块。要增加剪辑方法，可以在 `skills/` 下添加符合 Agent Skills 格式的目录。`highlights.json` 记下所用 Skill 的名称和 SHA-256，`trace_view` 还会显示选择理由、文件路径和字节数。空字幕不调用模型。

默认按 3400 token 的输入预算在字幕边界分块，相邻块按时间重叠，默认以候选最长时长为下限（90 秒，频道规则可以收窄）。可以用 `--budget-tokens` 调整预算，用 `--overlap-seconds` 增加重叠。预算无法同时保留所需重叠和下一句时，会在发送候选请求前报错。默认使用 DeepSeek V4 tokenizer，首次下载后保存在 `cache/tokenizers/`。其他路由可通过 `--tokenizer` 指定本地 tokenizer JSON。每块的 `highlights.context/chunk-*.json` 记录字幕 ID 范围、各部分估算 token、校验轮数和 API 用量。超预算的请求直接报错，字幕不会被截断。

每块提取最多 3 条候选。代码按句子时间验证 15–90 秒的片段，优先保留高分片段并去除时间重叠。同分优先选入选次数少的块，块的入选次数也相同时优先补离已选片段较远的位置。结果按时间写入 `highlights.json`，默认保留至多 5 条，可用 `--limit` 设为 3–5。每块向 `events.jsonl` 追加一条 `highlights.chunk_finished` 事件，附带已知美元费用和未知费用调用数。这个命令只生成候选记录，切片在后续步骤执行。

## 审片与切片

```bash
python -m pipeline.clips runs/clip-… "/path/to/original.mp4" --thinking disabled
```

传入生成该 run 字幕的原始视频。审片先读 `highlights.json` 和 `transcript.json`，逐条比较片内字幕与前后各最多 10 句的片外字幕。模型检查是否有实质内容、开头是否引出话题、结尾是否讲完，并为每项给出理由。缺实质内容时必须丢弃，首尾有缺陷时尝试调整切点。

每条候选最多审 2 轮。未复审的新切点不会出片。若轮次用尽仍有首尾问题，保留最近一次确认有实质内容且时长合规的切点。`clip_review.json` 用 `boundary_fallback` 和 `fallback_round` 记录这种放行，并保留逐轮检查、判决和被替换的切点。

用 `python -m tools.trace_view runs/<id>` 查看切片任务的阶段树、耗时和模型费用。
`trace.jsonl` 还记录分块范围、候选的逐轮审片结果和最终切点。脱敏后的完整模型输入和输出单独保存在
`trace/<span_id>.json`，其中可能含有视频字幕，请按源素材的权限管理这些本地文件。

通过后才重新编码到 `clips/clip_01.mp4` 等文件。逐句字幕使用 ASR 的时间戳减去片段起点，烧录时可通过 `--font` 指定 CJK 字体。每条 MP4 都需通过 ffprobe 的音视频流和时长校验，最终 `clips.json` 记录实际切点、计划与实测时长、文件路径和 SHA-256。
源视频已有烧录字幕时，可传入 `--source-caption-height 92` 先遮挡成片底部 92 像素，再烧录新字幕。

## 定向切片

```bash
python -m pip install -r requirements-retrieval.txt
python -m pipeline.clip_query runs/<run_id> "康德讲把人当目的，不要当手段"
python -m evals.run_retrieval runs/<run_id>
```

定向切片读取已有的 `transcript.json`。新转写会记录源视频位置，旧 run 可通过
`--video /path/to/original.mp4` 指定源视频。源视频已有烧录字幕时同样可用 `--source-caption-height`。

字幕按约 40 秒一段、20 秒一步建索引，窗口在句子边界切分。本地 BGE 向量按音轨和转写内容缓存，
同一份字幕换个主题时只计算新查询的向量。BM25 和余弦相似度各取前 20，由 RRF 合并排名，前 3 个窗口及附近的
字幕交给模型选段。几十到几百个窗口可用 NumPy 直接计算。片库扩大到跨视频检索、并发查询或增量索引时，
再根据实测延迟和内存决定是否引入向量索引服务。

模型可返回空候选，此时打印「没找到」。候选须通过原有审片和 ffprobe 验收，结果写到
`queries/<主题哈希>/`，含 `query.json`、`clip_review.json`、`clips.json` 和通过时的
`clips/clip_01.mp4`。召回评测使用 `evals/retrieval.json` 中绑定到指定音轨的人工标注，
取前三个窗口，任一个与标注区间有正时长的交集即为命中。评测不调用聊天模型。

## 频道偏好

```bash
python -m memory --channel demo set duration '{"max_seconds":60}'
python -m memory --channel demo set banned_words '["必看","？"]'
python -m pipeline.highlights runs/<run_id> --channel demo
python -m pipeline.clip_query runs/<run_id> "要切出的主题" --channel demo

python -m memory --channel demo propose runs/<run_id> "标题太标题党，希望用平实陈述句"
python -m memory --channel demo approve <偏好ID>
python -m memory --channel demo show
```

`set` 由当前操作者直接批准。也可设置 `title_style`（最多 100 字，直接传文本）、
`max_title_chars`（1–28 的整数）。`duration` 用对象指定 `min_seconds` 和 `max_seconds`，
省略一端时沿用默认的 15 或 90 秒。`banned_words` 检查标题子串，也支持标点。
`propose` 根据一次 run 的反馈生成待审批偏好，只有 `approve` 后才生效。同一频道同一字段以最近批准的版本为准。

记录保存在本地 `memory/channels/<频道名>/` 的 Markdown 文件里。高光和定向切片通过 `--channel`
选择频道，产物记录本次用到的偏好值、记录 ID 和 Markdown 文件的 SHA-256。
`pipeline.clips` 默认沿用 `highlights.json` 里的偏好快照，也可以用 `--channel` 改用频道当前偏好。
如果旧候选的标题不符合新规则，审片会跳过该候选，重新提取高光可以应用新的标题约束。

## 本机切片与主题成片网页

安装服务和 ASR 依赖，准备好 FFmpeg、ffprobe、CJK 字体和现有的 `LLM_*` 配置。
在本地 `.env` 中追加邀请码配置。每位使用者一个随机 ASCII 码，多个码用逗号分隔。

```dotenv
CLIP_INVITE_CODES=replace-with-a-random-code,replace-with-another-random-code
```

```bash
python -m pip install -r requirements-service.txt
python -m uvicorn service.app:app --host 127.0.0.1 --port 8763 --env-file .env
```

打开 `http://127.0.0.1:8763/`，选择视频切片或主题成片。完成后可在网页播放和下载 MP4。
两类任务共用一个串行 worker 和邀请码配额，每个码按服务本地日期每天最多提交 3 次，
准入拒绝不扣次数。切片视频须为本人内容并包含音频和画面，上限为 1 GB 和 30 分钟。
主题成片还需要配置 MiniMax。缺少密钥时入口返回 503，主题限 1–200 字，目标时长限 15–60 秒。
网页默认使用 MiniMax 异步配音。如果供应商的异步任务长时间处于 Processing，可设置
`VIDEO_AGENT_SYNC_VOICE=1` 让新网页任务使用同步配音。已提交的异步任务仍可用原任务号查询。

`POST /runs` 接收原始视频字节，请求头为 `Content-Type: application/octet-stream`、
`X-Invite-Code` 和 `X-Own-Content: true`。通过大小、时长等检查后返回 HTTP 202 和 `run_id`。
`POST /videos` 接收 JSON 对象 `{"topic":"自行车如何保持平衡？","seconds":50}`，同样使用
`X-Invite-Code`，返回 HTTP 202 和 `run_id`。
`GET /runs/{id}` 读取 `runs/<id>/status.json` 中的阶段、错误和切片列表，
`GET /runs/{id}/clips/{name}` 提供切片，`GET /runs/{id}/video` 提供主题成片。两个接口都支持
Range 请求。任务链接可直接查看进度与结果，请勿公开转发。

worker 先把阶段写入 `progress.jsonl`，`GET /runs/{id}/events` 再通过 SSE 推送。刷新页面可重放已记录的
阶段，连接自动恢复时按 `Last-Event-ID` 补发后续事件。关闭页面后，已经提交的任务继续运行。
`POST /runs/{id}/cancel` 需使用提交任务时的邀请码。排队任务立即进入 `cancelled`，执行中的任务
在当前阶段结束后取消，已生成的图片和音频仍在 run 目录。取消后不退还提交次数。
服务重启时，之前未到终态的任务会标记为失败，已有阶段记录仍可读取。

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
| `cache/` | 跨 run 复用的图片和音频，不入库 |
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

设置 `LLM_FALLBACK_MODEL` 可为分镜和高光提取添加备用路由。`LLM_FALLBACK_BASE_URL` 和 `LLM_FALLBACK_API_KEY` 可分别覆盖接口和密钥，缺省时继承主路由对应的配置。备用模型未设置时，每轮只调用主路由。备用模型需要支持同样的 Chat Completions 请求参数，包括显式设置的思考模式。

DeepSeek 默认沿用服务端的思考设置。如需指定，可以加 `--thinking enabled` 或 `--thinking disabled`。输出由 agent 校验分镜 JSON 和旁白时长。

```bash
python cli.py "为什么自行车骑起来不会倒？" --seconds 20
```

每次分镜生成都会在 `runs/<时间戳>/run.json` 记录结果、主题、目标时长、模型、思考请求参数、UTC 开始时间、总耗时及按轮次排列的模型调用耗时。`request_parameters.thinking` 为 `null` 表示请求沿用服务端默认设置。耗时单位为秒，失败的模型调用也计入轮数。

CLI 和评测在运行开始时创建 `runs/<run_id>/events.jsonl`，每个阶段追加并刷新一行 JSON。每行包含目录名 `run_id`、从 0 连续递增的 `seq`、UTC 时间 `ts`、事件类型 `type` 和摘要 `data`。可以按 `seq` 从上次读到的位置继续读取。

- `run.started` 表示运行已开始。`round.started` 和 `round.finished` 记录从 1 开始的轮次及阶段 `initial` 或 `repair`。轮次结束时记录校验或调用结果 `valid`、`invalid` 或 `model_call_failed`，以及错误码、模型调用耗时（秒）和实际响应模型。
- 产物写完后追加 `run.completed` 或 `run.failed`。意外异常和 Ctrl+C 会先尝试记录 `run.failed`，原因分别为 `unexpected_error` 和 `interrupted`，再原样抛出异常。`unexpected_error` 的 `error_class` 只记录异常类名。进程被强制终止时，可以用最后一条完整事件定位进度。
- 事件只保存脱敏后的摘要，模型输出预览仍由 `attempts.json` 保存。

`round_transport` 与 `round_durations_seconds` 按轮对应，记录该轮的 `attempt_count`、按尝试顺序排列的 `error_codes`（`null` 代表成功）和累计等待秒数 `wait_seconds`。`routes` 按顺序保留各路由的配置模型、传输尝试、等待时间和终止错误码。`served_route` 从 1 开始编号，`served_model` 优先采用接口返回的模型名，缺失时使用该路由配置的模型名。顶层 `model` 是配置的主模型，`served_model` 是最后一轮的实际回答模型。最后一轮调用失败时，顶层 `served_model` 为 `null`。

各路由的 `billing_attempts` 按发送顺序记录请求模型、UTC 发送时间、用量和估算费用（美元）。用量分为缓存命中 `hit`、未命中 `miss`、输出 `output` 和其中的推理 `reasoning`。每轮及整次运行的 `usage` 分别汇总已有记录的 token 数，全无记录的字段为 `null`。报价按发送请求时所用的模型和 UTC 时段确定，推理 token 已计入输出。缺少用量或价格时，`cost_usd` 为 `null`。已经发起但拿不到用量的失败请求也记为未知费用。每轮的 `cost` 汇总已知费用与未知调用数，顶层 `cost` 还区分总计、首轮和修复轮。价格取自 2026-12-09 的 [DeepSeek 价格页](https://api-docs.deepseek.com/quick_start/pricing/)，估算暂按星期和时段计算，未校正中国法定节假日。

各轮共享整次分镜生成预算，默认 180 秒，可用 `--max-seconds` 调整，实际设置记入 `run.json` 的 `max_seconds`。每轮最多 60 秒，主备共享该轮剩余时间。每条路由最多尝试 3 次，单次等待最多 8 秒。`Retry-After` 或 `retry-after-ms` 超过等待上限或剩余时间时，该路由停止重试。主路由结束后，限流、过载、超时、网络故障或响应结构异常可以触发切换。SDK 保持 `max_retries=0`，由 runtime 统一控制重试和记录。

HTTPX 的读取超时约束等待下一块数据的时间。DeepSeek 等待开始推理时会发送空行保活，普通读取超时会被空行持续刷新。模型客户端现在每收到一块响应数据就检查绝对截止时间，逾期时关闭响应并报告超时。检查发生在数据块交付时，响应头到来前或底层读取阻塞期间仍由 HTTPX 的阶段超时处理。指定 transport 后，HTTPX 的环境代理不再自动装载。参见 [DeepSeek 限速与隔离](https://api-docs.deepseek.com/zh-cn/quick_start/rate_limit/#请求保活机制) 和 [HTTPX 超时文档](https://www.python-httpx.org/advanced/timeouts/#fine-tuning-the-configuration)。

主备均失败时，上抛最后一条已执行路由的原始错误，较早路由的错误仍保存在 `round_transport`。例如主路由过载且备用路由认证失败时，最终错误码为 `authentication`，评测会中止批次。

`prompt_version` 取首轮分镜模板去掉扩展名后的文件名，当前默认 `v2`。v2 要求分镜包含全片画风 `style`，并按开场钩子、现象、原理、后果和呼应规划镜头。v1 模板保留供对照。`prompt_fingerprint` 是首轮 system 和 user 消息按顺序序列化为紧凑 UTF-8 JSON 后的 SHA-256 十六进制值。

旁白上限为每秒 3.4 字，含标点和内部空白。这个上限略低于 12 段历史配音去重后的实测中位数 3.47 字/秒。评测和审片返工沿用同一个上限。

运行成功或因已知错误结束时写入 `attempts.json`，保留各轮的校验失败记录。首轮通过时是空数组。

- `success` 额外写入 `storyboard.json`。
- `repair_exhausted` 在 `run.json` 记录最后一轮的错误码，并退出 1。
- `model_call_failed` 在 `run.json` 的 `error_type` 记录最终错误码，如 `authentication` 或 `overloaded`，并退出 1。
- `timeout` 表示整次分镜生成预算耗尽，`error_type` 同为 `timeout`，并退出 1。未启动的修复轮不计入 `round_count`。

## 重复评测

`python -m evals.run_eval --repeat 3 --thinking disabled` 对三个主题各运行三次，打印每题的通过数、首轮通过数、平均修复轮数和执行失败数。用例、评分口径和落盘路径见 [评测说明](evals/README.md)。

## 状态

学习项目，按阶段推进。

## 逐镜生成图片

拿到成功运行的 `storyboard.json` 后，设置 `MINIMAX_API_KEY`，再运行：

```bash
python -m pipeline.images runs/<run_id>
```

`MINIMAX_BASE_URL` 默认是国内站 `https://api.minimaxi.com`。使用国际站的 Key 时设成
`https://api.minimax.io`。每镜用全片 `style`、本镜 `visual` 和「画面中不要出现任何文字」组成提示词，
并共用相同的 seed。命令逐镜生成 1280×720 的图片，立即下载并转换成 PNG。成品在 `images/shot_01.png`
等路径，`images.json` 记录每镜的提示词、seed、模型、trace ID、状态以及估算金额
`cost` 和币种 `currency`。国内站每张 0.025 CNY，国际站每张 0.0035 USD。
[国内定价](https://platform.minimax.cn/docs/pricing/overview) · [国际定价](https://platform.minimax.io/docs/pricing/overview)
有镜头失败时会处理完其他镜头，最后退出 1。用清单里的 `status` 和 `path` 判断当前产物。

分镜的 `source` 省略时按 `image` 处理。v2 优先把关键机制、结构和对比交给 `diagram`，
全片最多两镜。`pipeline.images` 和 `pipeline.video` 会自动调用示意图工具。
两个命令的 `--thinking` 可控制示意图代码生成的思考模式。审片要求重画时，示意图沿用同一个工具。

MiniMax 明确返回 1002 时最多重试两次，分别等待 1 秒、2 秒。请求超时或断网
可能已生成并扣费，程序不会自动重发。图片已生成但下载失败时，仍记录该次生成的
估算费用和 trace ID。站点未知或生成费用无法确认时，两个费用字段均为 `null`。

## 逐镜配音

沿用出图的 `MINIMAX_API_KEY` 和 `MINIMAX_BASE_URL`，运行：

```bash
python -m pipeline.voice runs/<run_id>
```

每镜使用 `speech-2.8-turbo` 和固定音色 `Chinese (Mandarin)_Lyrical_Voice`。
默认提交异步任务，轮询后从 MiniMax 返回的 TAR 读取 MP3，保存为 `audio/shot_01.mp3` 等文件。
`voice.json` 记录分镜秒数、TAR 内 `.extra` 的音频时长（缺失时用 `ffprobe`）和差值
`delta_seconds = actual_seconds - storyboard_seconds`。正值表示配音比镜头长。
费用按站点标价和 MiniMax 返回的 `usage_characters` 计算，缺用量或站点价格时
`cost` 和 `currency` 为 `null`。[MiniMax 异步提交接口](https://platform.minimax.cn/docs/api-reference/speech-t2a-async-create)

每镜的提交历史保存在 `voice_tasks.json`。发请求前写入 `submitting`，收到任务号后立即原子写入
`submitted`。Ctrl+C 或进程被杀后，对同一运行目录重跑即可按原任务号查询，查询和下载不占付费额度。
已成功且本地 MP3 哈希匹配的镜头直接跳过。供应商明确报告任务过期或下载返回 HTTP 404/410 时，
台账会保留旧任务并标记过期，每镜本次最多重新提交一次，仍受付费上限约束。

停在 `submitting` 且没有任务号，或提交时发生结果不明的故障，台账会标记 `unknown`。
确认供应商的任务和账单后，可用 `--resubmit-unknown` 允许再次付费提交，原记录会保留。
提交时只有明确拒绝生成的业务码 1002、1039 会重试，最多两次。查询暂时出错或轮询超时后，
任务号会保留，下一次启动可以接着查。有任一镜失败时配音命令退出 1。
没有异步台账的运行可用 `--sync-voice` 走原同步接口。

## 从分镜生成 MP4

需要 PATH 中的 `ffmpeg`（含 `libx264`、AAC 和 `zoompan`）及 `ffprobe`。
字幕使用系统 CJK 字体。未能自动找到时，用 `--font /path/to/NotoSansCJK-Regular.ttc` 指定字体。

```bash
python -m pipeline.video runs/<run_id>
```

命令依次准备图片、配音、合成，任一步失败即以非零状态退出。已有图片和音频时，可用
`python -m pipeline.render runs/<run_id>` 只做本地合成。

需要试验 HTML 运镜时，可用已有配音渲染 10 秒示意动画。先安装本地渲染依赖，再选择一镜配音（不超过 10 秒）：

```bash
python -m pip install -r requirements-render.txt
python -m playwright install --only-shell chromium
python -m render.preview runs/<run_id> --shot 4 --title "水结冰，密度为何下降？"
```

输出 `html-preview.mp4`。画面按 30 fps 从 `render/scene.html` 取样，字幕优先用已保存的句级时间戳，缺少时间戳时沿用按配音时长分配的逻辑。

已有 `voice.json` 和配音文件时，可让模型为完整旁白（最多八句）写代码动画。在配置好 LLM 环境变量后运行：

```bash
python -m render.animation runs/<run_id> --thinking disabled
```

输出 `knowledge-animation.mp4`。可用 `--lines N` 只制作前 N 句。全片模式按镜头规划时长和实际配音时长取较大值补静音，`timeline.json` 保存真实句级时间及场景结束时间，`animation-storyboard.json` 保存逐句分镜，`trace.jsonl` 保存 Skill、模型调用和校验记录。旧的一句一文件配音使用 MP3 的实测时长。单个配音文件有多句时，入口需要该文件的句级时间戳。

动画通过代码校验后自动审片。需配置支持图像输入的模型路由（`LLM_SUPPORTS_VISION=1`），可用 `LLM_ANIMATION_REVIEW_MODEL` 指定同一 API 下专门的视觉审片模型。审片请求使用独立上下文，不包含代码和上轮分数。审片包保存在 `review/r<轮次>/`，结果写入 `animation-review.json`。四项均达到 7 分时由宿主直接接受。其余情况由决策模型依据分数、问题、动作历史及预算选择 `revise_code`、`revise_storyboard` 或 `accept`，工具经 `ToolRuntime.invoke` 执行。最多 3 次修改（加上初版最多 4 版），同一动作对同一句最多执行两次；耗尽预算或连续两次出错时，宿主选总分最高的已审版本，同分保留较早版本。每版分镜与代码分别保存，`animation-review.json` 中的 `decisions` 和 `trace.jsonl` 可追溯每次决策。

每镜时长取分镜秒数和本地 MP3 时长的较大值，再向上对齐到 25 fps 的整帧。
普通镜头按镜号轮换推近、拉远、左移和右移。示意图保留边缘余量，只做轻微推近。
每镜首尾加 0.3 秒淡入淡出。音频在实际配音范围内淡入淡出，短于画面的部分补静音。
字幕使用 40 像素字号，按句显示在底部半透明底条上，太长时再分成单行短句。
优先使用异步配音归档 `.titles` 的时间戳。同一条时间记录含多句或需要拆行时，只在该记录的时间范围内按字数拆分。
缺少时间戳时，按字数比例分配本地 MP3 的实测时长。
片段保存为 `segments/shot_01.mp4` 等文件，再直接拼接成 `final.mp4`。
拼接后统一把整片音轨处理到目标 −14 LUFS，视频流直接复制。
如需背景音乐，把有权使用的音乐放进 run 目录，用 `--bgm` 指定文件。
程序按实测综合响度让音乐比配音低约 18 dB，循环铺到片尾，再对混好的整片音轨统一做响度处理。
成片、重合成和审片三个入口都可使用该选项。

```bash
python -m pipeline.render runs/<run_id> --bgm runs/<run_id>/bgm.wav
```

`ffprobe` 确认成片同时具有音频流和视频流，且与各镜渲染时长之和相差不超过 0.3 秒后，
会发布 `final.mp4` 并写入 `render.json`，其中记录渲染时长、运镜、字幕时间范围与来源、成片时长和 SHA-256。

从首镜探测到成片校验，全程共用 300 秒的合成预算。每次启动 `ffmpeg` 或 `ffprobe` 时取单步上限和剩余时间的较小值。
macOS 和 Linux 上，每条命令在独立进程组里运行，超时后终止整组并等待回收直接子进程。Windows 沿用直接子进程的超时处理。
合成超时、命令失败或校验失败时，`render.json` 记录 `status: "failed"`、`error_code`（`timeout`、
`ffmpeg_failed` 或 `verify_failed`）、`stage`、镜头编号 `shot`（拼接或成片校验时为 `null`）和 `elapsed_seconds`。
失败后没有 `final.mp4`，已经成功渲染的片段会保留。

工具运行时将本地合成超时标记为 `TIMEOUT`、`retryable: true`，因为重试合成只消耗本地算力。
出图和配音超时后，上游可能已经生成并扣费，因此仍标为 `retryable: false`。

### 图片和配音缓存

`pipeline.images`、`pipeline.voice` 和 `pipeline.video` 默认查项目目录下的 `cache/image/` 和
`cache/voice/`。缓存键是 MiniMax 请求体和 `cache_version` 按键排序后计算的 SHA-256。请求体包含
模型和实际生成参数，键里省略 `run_id` 和 API Key，同一项目的不同 run 可复用相同素材。
上游模型以同一个名字改变行为或本地转码流程变化时，可提升 `cache_version` 使旧条目失效。

成功的请求先原子写入 PNG 或 MP3，再原子写入同名 JSON，保留生成时间、产物 SHA-256 和原始元数据。
两份文件都在且哈希吻合才会命中。命中时素材会写到当前 run，逐镜清单记录 `status: "cached"`、
本次 `cost: 0`、原始 trace ID 和币种。`pipeline.video` 仍会重新渲染并校验 MP4。
这三个命令都接受 `--no-cache`，绕过跨运行缓存读写。出图和新配音请求可能产生费用。
同一运行内的异步任务仍由 `voice_tasks.json` 恢复。

## 分镜审片与逐镜返工

```bash
LLM_SUPPORTS_VISION=1 python -m pipeline.review runs/<run_id> --thinking disabled
```

运行目录需要已有每镜的图片和音频。请将 `LLM_MODEL` 配成支持图片的 Chat Completions 模型，并为对应主路由设置
`LLM_SUPPORTS_VISION=1`。支持图片的备用路由可设置 `LLM_FALLBACK_SUPPORTS_VISION=1`，带图请求会跳过其余路由。
模型每轮通读全片，并对照每镜的实际图片（缩到长边最多 512 像素）和旁白，检查事实、前后衔接及全片是否讲清主旨。
返回 `pass` 时，须为每镜提供一条 `ok: true` 的签字和观察说明。签字或证据有缺项时，缺项列表会回喂给下一轮。
每轮返回一个 JSON 决策，返工只改一镜的一项，调用原有工具重新出图或配音。
旁白改写仍需满足原分镜的字符上限。模型输出不合法或工具执行失败时，下一轮会收到错误信息。

每次审片最多 4 轮，同一动作对同一镜最多执行 2 次。付费次数与之前的出图、配音共用同一个 run 的审计账本。
如需提高总额度，由操作者加 `--paid-call-limit N`。`review.json` 记录本次每轮决策、执行结果和最终停止原因。
成功返工写入 `storyboard.reviewed.json`，原始 `storyboard.json` 保留。再次审片从已落盘的修订稿开始，
保留历次审片记录。程序会在第一轮前用已落盘的原参数查询未完成的配音返工，成功后先更新修订稿。
`review.json` 的 `recoveries` 记录查询结果，查单不占审片轮次和付费额度。仍有配音任务未决的镜头暂时禁止返工，
模型会收到 `VOICE_TASK_PENDING`。没有任务号的未决提交需要人工核实。

循环停止后，用最后一版可用素材合成一次 `final.mp4`。逐镜签字齐全、代码采集的证据完整且成片校验通过后，
程序才写入 `completion.json` 并退出 0。记录包含缩图前的图片哈希、音频哈希、实测音频秒数、旁白和成片哈希。
以下命令只读本地文件，列出变更或缺失项，完成记录过期时退出非零。重新合成后若 MP4 字节相同，原记录仍然有效。

```bash
python -m pipeline.review runs/<run_id> --check
```

## 用代码绘制镜头示意图

已经有分镜时，可以让模型为指定镜头写 Matplotlib 代码。例如把第 3 镜换成自行车转向示意图：

```bash
python -m pipeline.diagram runs/<run_id> --shot 3 --thinking disabled
```

命令优先读取已审片的分镜。脚本执行失败时，模型收到脱敏后最多 2000 字符的诊断和上一版代码，
最多修复两次。只有校验通过的 `out.png` 才会替换本镜图片。替换后重新运行审片，
用新的图片完成签字、合成和哈希校验。已有完成记录里的旧图片哈希仍可用于判断是否过期。
示意图由 `local_write` 工具执行，不占媒体生成额度。工具快照记在 `diagram_tools.json`，
调用审计写入同一份 `tool_calls.jsonl`。可用 `VIDEO_AGENT_DISABLED_TOOLS=render_shot_diagram` 停用。

绘图每次在新建的临时目录里启动 `python -I`，只传入 `PATH` 和 `MPLBACKEND=Agg`。
超时后终止并回收整个子进程组。父进程只接收通过大小和 Pillow 校验的 `out.png`。
子进程仍具有宿主账号的文件和网络权限。运行不可信代码时，需要由容器或 microVM 限制这些权限。

## Function Calling 工具

| 工具 | 模型可传参数 | 成功结果 |
| --- | --- | --- |
| `generate_shot_image` | `shot`、`prompt` | 图片相对路径、费用、币种、是否命中缓存 |
| `synthesize_shot_voice` | `shot`、`text` | 音频相对路径、时长、费用、币种、是否命中缓存 |
| `render_video` | 空对象 `{}` | 成片相对路径、实测时长、SHA-256 |
| `render_shot_diagram` | `shot`、`code` | 示意图相对路径、SHA-256 |

`toolkit` 管理工具定义和执行，`tools` 提供 MiniMax 和 FFmpeg 适配器。
`ToolRegistry` 按工具名和版本注册定义，当前工具均为 v1。`ToolSnapshot.provider_tools()`
导出模型可见的输入 Schema。每个 run 的 `tools.json` 记录工具名、版本和 Input Schema 的
SHA-256。再次操作同一目录会沿用固定的版本和指纹。

`pipeline.video` 和各阶段命令共用 `ToolRuntime.invoke`。准备阶段校验参数和镜头范围，
执行阶段调用 handler，收尾阶段校验输出并组装响应。停用名单由构造参数 `disabled` 注入，
也可通过环境变量 `VIDEO_AGENT_DISABLED_TOOLS` 指定逗号分隔的工具名，每次调用实时读取。
出图和配音是 `paid`，合成是 `local_write`。已知工具故障编码为 `ToolError`，编程异常继续上抛。

### 付费上限和审计

每个 run 默认允许「镜头数 × 2」次付费调用。缓存校验通过时，即使额度已满也可以复用素材。
缓存未命中时，runtime 在调用供应商前检查额度。到达上限返回 `APPROVAL_REQUIRED`，操作员可以
用 `--paid-call-limit N` 指定新的总上限后重跑当前命令。

```bash
python -m pipeline.video runs/<run_id> --paid-call-limit 8
```

`pipeline.images` 和 `pipeline.voice` 也接受该参数。已用次数跨命令和进程重启累计，
上限覆盖值只适用于本次命令。日志启用治理前的旧记录没有足够信息区分缓存和付费调用，
因此累计从第一条含付费占用信息的记录开始。明确拒绝生成的调用会释放名额。超时、断网、
下载失败等无法确认账单的结果保留名额。合成超时可重试，付费工具只允许重试供应商明确拒绝的业务限流。

`tool_calls.jsonl` 每次追加 `decision` 和 `execution` 两条记录，通过 `invocation_id` 关联。
前者记录放行、拒绝或待确认及其原因，付费决策可查已用次数、上限和规则来源。CLI 调高上限时
会记录本地用户名。后者记录执行结果、跳过状态或错误码。两条都记录参数 SHA-256，避免写入原始参数。
运行记录写入前会替换已知密钥 `MINIMAX_API_KEY` 和 `LLM_API_KEY` 的原始值。
