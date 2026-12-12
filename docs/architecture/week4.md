# 第 4 周架构：质量冲刺——规划层定方向，执行层按类型路由

> 快照：第 4 周结束时（2026-12-12）的架构。本文件不再随代码修改，后续变化写进新的阶段文件，见 [架构演进](README.md)。分镜生成、工具运行层、审片循环的主体没有结构变化，见 [week1.md](week1.md)、[week2.md](week2.md)、[week3.md](week3.md)。

一句话：**本周不加基础设施，只修成片质量。规划层第一次产出全局约束（画风 style、每镜画法 source），执行层按它们拼提示词、选工具；合成层补齐了逐句字幕、转场、运镜、BGM 和响度。**

## 调用链

![第 4 周架构图](week4.svg)

实线是调用方向，虚线是落盘记录。配色沿用第 3 周：紫色为编排入口，粉色为 Agent 规划与决策，蓝色为工具运行层，青色为外部能力适配，珊瑚色为外部服务和子进程，橙色为记录。本周新增或改动的节点标了「新」。

<details>
<summary>Mermaid 源码</summary>

```mermaid
flowchart TD
    CLI["cli.py<br/>主题 + 目标时长"]

    subgraph PL["Agent 规划层（agent/ · prompts/ · schemas.py）"]
        direction TB
        V2["新 · prompts/storyboard/v2.j2<br/>3 秒钩子；钩子 → 现象 → 原理 → 后果 → 呼应<br/>6–8 镜；visual 不出现文字"]
        SB["新 · schemas.Storyboard<br/>style：全片画风（必填）<br/>shot.source：image | diagram（≤2 镜）<br/>旁白上限 3.4 字/秒（实测校准）"]
        V2 --> SB
    end

    CLI --> V2
    SB -.-> SBJ["storyboard.json"]

    IMG["新 · pipeline/images.py<br/>按 source 分发"]
    SBJ --> IMG

    subgraph TK["工具运行层与示意图生成（toolkit/ · pipeline/diagram.py）"]
        direction TB
        MEDIA["新 · media.py<br/>出图提示词 = style + visual + 「画面中不要出现任何文字」<br/>全片固定 seed"]
        DIAG["新 · pipeline/diagram.py · invoke_shot_diagram<br/>模型写 matplotlib（读 style，图内不加文字）<br/>沙箱执行，报错回喂"]
        COMP["新 · composition.py · render_run<br/>逐镜片段 → 拼接 → 母带 → 复核"]
    end

    IMG -->|"image"| MEDIA
    IMG -->|"diagram"| DIAG

    REVIEW["pipeline/review.py<br/>审片 → 返工 → 合成一次"]
    REVIEW -->|"rewrite_visual：示意图镜头"| DIAG
    REVIEW -->|"rewrite_visual：普通镜头"| MEDIA
    REVIEW --> COMP

    subgraph AD["外部能力适配（tools/）"]
        direction TB
        FF["新 · ffmpeg.py<br/>逐句字幕（40px 单行 + 底条）<br/>0.3 秒淡入淡出；运镜按镜号轮换<br/>BGM 按实测响度差压低约 18 dB<br/>loudnorm 两遍，目标 −14 LUFS"]
        TTS["新 · tts.py<br/>异步 TAR 解析 .titles 句级时间戳"]
    end

    COMP --> FF
    MEDIA --> MM["MiniMax image-01"]
    DIAG --> PY["Python 子进程<br/>matplotlib"]
    TTS --> MMT["MiniMax 异步 T2A"]
    FF --> FFM["ffmpeg / ffprobe"]

    FF -.-> RJ["新 · render.json<br/>每镜运镜、字幕时间与来源<br/>audio_master：目标响度、BGM 增益"]
    IMG -.-> IJ["images.json<br/>每镜实际发送的提示词、来源、失败原因"]

    classDef entry fill:#E5E7EB,stroke:#6B7280,color:#111827
    classDef orch fill:#EDE9FE,stroke:#7C3AED,color:#2E1065
    classDef agent fill:#FCE7F3,stroke:#DB2777,color:#500724
    classDef tk fill:#DBEAFE,stroke:#2563EB,color:#172554
    classDef runtime fill:#CCFBF1,stroke:#0D9488,color:#042F2E
    classDef model fill:#FFE4DE,stroke:#E8604C,color:#4A1209
    classDef record fill:#FFEDD5,stroke:#EA580C,color:#431407
    class CLI entry
    class IMG,REVIEW orch
    class V2,SB agent
    class MEDIA,DIAG,COMP tk
    class FF,TTS runtime
    class MM,PY,MMT,FFM model
    class SBJ,RJ,IJ record
    style PL fill:#FFF5FA,stroke:#DB2777,color:#831843
    style TK fill:#F5F9FF,stroke:#2563EB,color:#1E3A8A
    style AD fill:#F2FDFB,stroke:#0D9488,color:#134E4A
```

</details>

## 各层职责（本周变化）

| 层 | 模块 | 负责 | 不负责 |
| --- | --- | --- | --- |
| Agent 规划 | `prompts/storyboard/v2.j2` | 导演要求：钩子、叙事结构、镜数、何时用示意图；机制镜的领域细节写进 visual | 画法实现 |
| Agent 规划 | `schemas.py` | `style` 必填；`source` 默认 image、全片最多 2 镜 diagram；旁白上限 3.4 字/秒 | 判断内容好坏 |
| 编排 | `pipeline/images.py` | 按 `source` 分发到出图或示意图，失败也写进 `images.json` | 拼提示词 |
| 工具运行层 | `toolkit/media.py` | 出图提示词由代码拼成 style + visual + 「不要文字」，固定 seed；缓存键按实际发送参数 | 画风判断 |
| 编排 | `pipeline/review.py` | 返工按镜头来源选工具，示意图镜头不会被 AI 出图覆盖 | — |
| 外部适配 | `tools/ffmpeg.py` | 字幕切句与定时、转场、运镜、BGM 混音、响度标准化 | 内容 |
| 外部适配 | `tools/tts.py` | 读取异步配音 TAR 里的 `.titles` 句级时间戳 | — |

## 关键规则

**规划层产出全局约束，执行层统一注入**：`style` 只生成一次、固定在 `storyboard.json`，首次出图和审片返工都通过同一个函数拼提示词。类比前端设计系统的主题变量。

**硬约束由代码兜底**：「画面不要文字」既写在规划提示词里，也由代码拼进每次出图请求；「最多 2 镜示意图」既写在提示词里，也由 schema 校验，超了走修复循环。

**规划假设用执行数据校准**：旁白上限从拍脑袋的 4.5 字/秒改为旧配音实测中位数 3.47 字/秒下取 3.4，之后每镜配音偏差收敛到 ±1.5 秒内。

**产物不能携带关于自身的结论**：真跑中看图审片把画成三角网格的晶格签成了六角晶格。对照实验：不给旁白、512 缩略图和原图都答错；遮掉图内英文标注（"hydrogen bonds hold open hexagons"）后两种分辨率都答对。所以示意图改为不加任何文字，领域细节由规划层写进 visual，示意图工具只保留通用画法规则。

**字幕时间优先用真实数据**：先用 `.titles` 的毫秒时间戳，同一条记录有多句时在它的区间内按字数拆；没有时间戳时按实测配音时长估算，`render.json` 记录来源（minimax / hybrid / estimated）。

## 一次运行留下什么（本周变化）

| 文件 | 变化 |
| --- | --- |
| `storyboard.json` | 新增 `style`、每镜 `source` |
| `images.json` | `prompt` 记录实际发送的拼装提示词；示意图镜头记 `source: diagram` |
| `render.json` | 每镜运镜、字幕时间段与来源；`audio_master` 记目标响度、BGM 相对路径与增益 |

## 第 4 周做题顺序

| 题 | 内容 | PR |
| --- | --- | --- |
| 问题清单 | 17 条质量问题，根因是分镜提示词没有导演意图；主题换成「冰为什么浮在水上」 | — |
| ① 导演层 | style、v2 模板、出图提示词拼装、字数上限校准 | #32 |
| ② 示意图路由 | `source` 字段、按类型分发、返工路由；画风 A/B（不换模型） | #33、#34 |
| ③ 包装 | 示意图去字、逐句字幕、转场、运镜 | #35 |
| BGM 与响度 | 按实测响度压 BGM、loudnorm −14 LUFS | #36（经 #38 合回 main） |

## 结果与已知边界

- demo：「冰为什么浮在水上」50.141 秒、7 镜（2 镜示意图），−14.58 LUFS、真峰值 −1.25 dBTP。
- 画风仍有漂移（写实与扁平混用），只靠文字 style 加固定 seed 不够；同提示词 A/B 下 MiniMax H3-Image 更一致但偏玻璃写实。
- 第 4 镜晶格是手动重跑示意图画对的；去掉图内文字后，审片在带旁白的情况下能否自己发现画错，未再验证。
- 原计划的成片评分评测（v1 vs v2 对比表）跳过。
- 第 4 周结束时的复盘：对照 Claude Code + 知识动画 skill（coding agent 写 HTML/Canvas 动画、`render(t)` 纯函数逐帧渲染、约千行可量化的风格规范、独立子 agent 按 9 个维度审片），差距主要在画面形式和品味规范，不在规划→执行的流程。继续在画质上追赶收益有限，第 5 周转向长视频切片 Agent，复用现有的运行时、工具层、中断恢复、审片和评测。
