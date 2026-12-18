# 第 8 周架构：代码渲染知识讲解动画——模型写 render(t)、沙箱校验、独立审片返工

> 快照：第 8 周结束时（2026-12-18）的架构。本文件不再随代码修改，后续变化写进新的阶段文件，见 [架构演进](README.md)。部署、SSE 和切片 Skill 见 [week7.md](week7.md)。

一句话：**画面从“每镜生成一张图”改成“模型写一个纯函数 `render(t)`”。宿主用配音时间轴和 Skill 约束模型，先出逐句分镜再出函数体；函数在离线 Chromium 的 Worker 里执行，过静态检查、SVG 白名单、文字预算、冷热跳一致和死画面校验；再交给一个只看图的独立审片员打分，不达标就带着问题返工，最多 3 轮，取最高分版本合成 MP4。**

方向调整的原因（12-17）：拆分镜逐镜出图总逃不开镜头之间的一致性问题。代码渲染把配色、字体、构图交给宿主固定，模型只负责“这句话画面怎么动”。思路参考 [AzenYes/leaderai-media-toolkit 的 lead-knowledge-animation](https://github.com/AzenYes/leaderai-media-toolkit/tree/main/skills/lead-knowledge-animation)（MIT），借鉴了工程契约、逐句分镜、信息预算和审片包，按无人值守服务重新实现。

## 调用链

![第 8 周架构图](week8.svg)

实线是调用方向，虚线是回喂、落盘或备选关系。配色沿用前几周：紫色为编排，粉色为模型决策（本周即**不可信输出**），青色为宿主强制的校验，黄色为 Skill，橙色为记录；本周新增蓝色为沙箱执行，灰色虚线框为保留的旧链路。

<details>
<summary>Mermaid 源码</summary>

```mermaid
flowchart TD
    IN["已有配音的 run<br/>voice.json + audio/shot_NN.mp3（主题成片第 1–4 周产物）"]
    CLI["python -m render.animation runs/&lt;id&gt; --lines 4"]

    subgraph HOST1["宿主准备（新 · render/timeline.py）"]
        direction TB
        TL["句级配音时间戳 → timeline.json<br/>每句 id / start / end / text，拼接配音轨"]
        SKL["skill.load · skills/knowledge-animation/SKILL.md<br/>逐句分镜表 · 信息预算 · 时间轴规则 · 工程契约 · 固定 theme<br/>改 · loader 按 metadata.workflow 与高光 Skill 隔离"]
    end

    subgraph MODEL["模型写的（DeepSeek · 不可信输出）"]
        direction TB
        SB["新 · 第 1 步 逐句分镜 JSON<br/>takeaway / action / large_text / small_text<br/>generate_validated：strict Schema + 句 ID 按序覆盖"]
        CG["新 · 第 2 步 render(t) 函数体<br/>只交函数体，时间写成 L[i].start + 偏移"]
        SB --> CG
    end

    subgraph GUARD["宿主强制的（新 · render/browser.py + animation_host.js）"]
        direction TB
        ST["静态检查：Math.random / Date.now / 计时器 /<br/>transition / fetch / Worker 等 → 拒绝"]
        TPL["宿主套模板：冻结的 theme（CSS 变量）+ 注入只读 L"]
        WL["输出白名单：9 种 SVG 元素、固定属性、颜色只能是 theme 变量<br/>每帧文字预算：1 处大字 + 小字与字幕合计 ≤2"]
        RT["运行时校验：每 0.5 秒冷跳 / 热跳逐像素一致<br/>页面报错拒绝 · 全片画面不变（死画面）拒绝"]
        ST --> TPL --> WL --> RT
    end

    subgraph BOX["沙箱执行（离线 Chromium）"]
        direction TB
        WK["Worker 里跑 render(t)：碰不到 DOM，只能返回字符串<br/>单帧超过 2 秒杀掉 Worker"]
        NET["CSP connect-src 'none' · offline=True · route 拦截全部请求<br/>浏览器沙箱 · 环境变量只留 PATH · 产物只写 runs/&lt;id&gt;/"]
        WK --- NET
    end

    subgraph REV["独立审片（新 · render/review_pack.py + review.py）"]
        direction TB
        PK["审片包：直接用 render(t) 取帧<br/>每句一张 0.5 秒联系表（标时间）<br/>每个交界一条 ±0.6 秒、0.1 秒一格转场条"]
        RJ["独立审片调用（网关 animation_review，独立上下文）<br/>只给时间轴 + 分镜 + 图片，不给代码和上轮分数<br/>4 项 1–10 分：讲对 / 看懂 / 变化 / 转场<br/>≤3 条问题，须有句 ID + 时间 + 区域 + 改法"]
        PK --> RJ
    end

    PICK["选版本：4 项都 ≥7 即通过<br/>否则最多 3 轮，取总分最高的已审版本"]
    MUX["合成 · tools/ffmpeg.py（复用题 1）<br/>30 fps 帧序列 + 拼接配音 + 逐句字幕 → knowledge-animation.mp4"]

    CLI --> IN --> TL
    TL --> SKL --> SB
    CG --> ST
    RT --> WK
    WK --> RT
    CG -. "失败原因 + 上一版代码回喂，最多修 2 次" .-> CG
    RT --> PK
    RJ -- "任一项 <7：问题 + 上一版代码返工<br/>新代码重过全部工程校验" --> CG
    RJ --> PICK --> MUX

    ALT["旧链路保留为备选渲染器<br/>每镜出图 / 示意图 + Ken Burns → pipeline.video"]
    IN -.-> ALT

    TL -.-> R1["timeline.json · animation-storyboard.json"]
    RJ -.-> R2["review/r&lt;N&gt;/ 联系表、转场条、render.js<br/>animation-review.json：每轮分数、问题、代码 sha256、停止原因"]
    RT -.-> R3["trace.jsonl · skill.load / animation.storyboard /<br/>code_generation / validate（phase、reason）/ review_pack / review / rework / mux"]

    classDef entry fill:#E5E7EB,stroke:#6B7280,color:#111827
    classDef orch fill:#EDE9FE,stroke:#7C3AED,color:#2E1065
    classDef agent fill:#FCE7F3,stroke:#DB2777,color:#500724
    classDef runtime fill:#CCFBF1,stroke:#0D9488,color:#042F2E
    classDef skill fill:#FEF9C3,stroke:#CA8A04,color:#422006
    classDef record fill:#FFEDD5,stroke:#EA580C,color:#431407
    classDef sandbox fill:#DBEAFE,stroke:#2563EB,color:#172554
    classDef old fill:#F3F4F6,stroke:#9CA3AF,color:#374151,stroke-dasharray:4
    class IN,CLI entry
    class TL,PICK,MUX orch
    class SB,CG,RJ agent
    class ST,TPL,WL,RT,PK runtime
    class SKL skill
    class WK,NET sandbox
    class R1,R2,R3 record
    class ALT old
    style HOST1 fill:#F8F5FF,stroke:#7C3AED,color:#4C1D95
    style MODEL fill:#FFF5FA,stroke:#DB2777,color:#831843
    style GUARD fill:#F0FDFA,stroke:#0D9488,color:#134E4A
    style BOX fill:#F5F9FF,stroke:#2563EB,color:#1E3A8A
    style REV fill:#FFF5FA,stroke:#DB2777,color:#831843
```

</details>

## 三层边界：谁写、谁管、在哪跑

| 层 | 内容 | 为什么这样分 |
| --- | --- | --- |
| 模型写的 | 逐句分镜 JSON、`render(t)` 函数体 | 只交一个函数，出错面和攻击面都最小；分镜先行，让代码有明确的“这句该演什么” |
| 宿主强制的 | HTML 模板、冻结的 theme、只读的 `L`、静态禁用词、SVG 元素/属性/颜色白名单、每帧文字预算、冷热跳与死画面校验 | 风格一致性靠代码保证，不靠 prompt 求；校验失败的原因能直接回喂给模型 |
| 沙箱执行的 | 离线 Chromium + Worker：CSP 断网、`offline`、拦截所有请求、单帧 2 秒超时、环境变量只留 `PATH` | 静态正则能被绕过（如 `self["fe"+"tch"]`），真正的安全边界在运行时 |

## 入口

| 入口 | 命令 | 说明 |
| --- | --- | --- |
| 代码动画 | `python -m render.animation runs/<id> --lines 4 --thinking disabled` | 需要已有配音的 run；审片需 `LLM_SUPPORTS_VISION=1`，可用 `LLM_ANIMATION_REVIEW_MODEL` 指定审片模型 |
| 渲染底座预览 | `python -m render.preview runs/<id> --shot 4 --title "…"` | 人写的 10 秒示意动画，验证逐帧与确定性 |
| 旧链路（备选） | `python -m pipeline.video runs/<id>` | 每镜出图 / 示意图 + Ken Burns，保留不删 |
| 查看 Trace | `python -m tools.trace_view runs/<id>` | 新增 `animation.*` 节点 |

## 各层职责（本周新增或改动）

| 层 | 模块 | 负责 | 不负责 |
| --- | --- | --- | --- |
| 渲染底座 | `render/scene.html`、`render/preview.py` | 冻结 theme；`render(t)` 算状态、`paint` 写 DOM；Playwright 30 fps 逐帧；`--disable-partial-raster` 保证跳帧像素一致 | 决定画什么 |
| 时间轴 | `render/timeline.py` | 从句级配音时间戳生成 `timeline.json`，拼接配音轨 | 合成配音 |
| Skill | `skills/knowledge-animation/SKILL.md`、`skills/loader.py` | 逐句分镜表、信息预算、时间轴规则、工程契约、固定配色字体；`metadata.workflow` 与高光 Skill 隔离 | 美术风格细节 |
| Agent | `render/animation.py` | 两步生成（分镜 → 函数体）；工程校验失败回喂上一版代码，最多修 2 次；审片返工循环与选版本 | 执行模型代码 |
| 校验 / 沙箱 | `render/browser.py`、`render/animation_host.js` | 静态检查；离线浏览器与 Worker；SVG 白名单与文字预算；冷热跳一致、死画面 | 判断内容对错 |
| 审片 | `render/review_pack.py`、`render/review.py` | 直接从 `render(t)` 取帧出联系表和转场条；独立上下文打 4 项分、列带时间点的问题 | 改代码 |
| 合成 | `tools/ffmpeg.py` | 帧序列 + 拼接配音（`join_narration`）+ 逐句字幕，时长容差 0.05 秒 | — |

## 关键规则

**render(t) 是纯函数**：同一个 `t` 永远得到同一帧，所以能随机访问任意一帧：校验时抽样、审片时直接取帧、不用解码 MP4。禁用随机数、系统时钟、计时器和 CSS transition。

**时间写成 `L[i].start + 偏移`**：Skill 规定怎么用 `L`，`timeline.json` 提供 `L` 里是什么。配音变了只需重生成时间轴。目前这条只写在 Skill 里，没有静态检查。

**校验分两种，回喂也分两种**：工程校验（能不能用）失败，回喂错误原因和上一版代码，最多修 2 次，修不好整次失败；内容审片（讲没讲对）不达标，回喂 ≤3 条带时间点的问题，最多 3 轮，修不好也交付最高分版本。

**审片员独立**：不给代码（审的是观众看到的画面），不给上一轮分数（避免锚定），提示里写明“画面和分镜冲突时以实际画面为准”。问题的时间点必须落在该句前后 0.6 秒内，否则回喂重来。

**返工不单调，所以选最高分**：同分保留较早版本；每轮代码的 sha256 写进 `animation-review.json`，能对上最终选的是哪一版。

## 一次运行留下什么（本周新增）

| 文件 | 内容 |
| --- | --- |
| `timeline.json` | 总时长与每句 id、start、end、text、来源 |
| `animation-storyboard.json` | Skill 名与 sha256、逐句分镜 |
| `review/r<N>/` | 每句联系表 `line-XX.jpg`、转场条 `boundary-XX-YY.jpg`、该轮 `render.js` |
| `animation-review.json` | 每轮分数与问题、代码 sha256、选中轮次、停止原因、未达标项 |
| `animation-render.js` | 最终采用的函数体 |
| `knowledge-animation.mp4` | 成片 |
| `trace.jsonl` | 新增 `skill.load`、`animation.storyboard`、`animation.code_generation`、`animation.validate`（phase、reason）、`animation.review_pack`、`animation.review`、`animation.rework`、`animation.mux` |

## 第 8 周做题顺序

| 题 | 内容 | PR |
| --- | --- | --- |
| ① 渲染底座 | theme + `render(t)` 纯函数，Playwright 逐帧，跳回重渲像素一致 | #55 |
| ② 模型写 render(t) | Skill、时间轴注入 `L`、两步生成、静态与运行时校验、离线沙箱 | #56 |
| ③ 独立审片 + 返工 | 审片包、4 项打分、带时间点的问题、最多 3 轮、最高分兜底 | #57 |
| ④ 收尾 | 本快照、README 展示与出处 | 本 PR |

## 结果与已知边界

- DeepSeek Flash（关思考）跑“冰为什么浮在水上”前 4 句：工程校验第 3 次通过（前两次分别因未放行的属性、文字超预算被拒）；46 个采样点冷热一致；674 帧、30 fps、22.47 秒。示例见 [docs/examples/knowledge-animation-review/](../examples/knowledge-animation-review/)。
- 审片三轮总分 26 → 28 → 27（满分 40），选第 2 版，`clarity` 6 分未达标。问题具体可查：交界处冰块跳变、浸没程度看不出、4℃ 密度没有可视指示、晶格被水线穿过。
- 已知边界：
  - **小细节审不出**：联系表每格 384px，第 4 句晶格中心多出的点没被识别。
  - **返工不单调**：返工只带本轮问题，第 1 轮指出的问题在第 3 轮复发。
  - **抽象概念的问题出在分镜**：“4℃ 最重”三轮都没过，只改代码修不好；同一句连续不过时应退回改分镜。
  - 只跑过 4 句、一个主题；确定性只在同一镜像和字体下成立；每轮都全量渲染 674 帧，审片其实只需要取样。
