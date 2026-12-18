---
name: knowledge-animation
description: 把知识讲解旁白或分镜规划成逐句的 HTML 代码动画。适用于用图形、位移和状态变化解释机制、结构或因果关系。
metadata:
  workflow: knowledge-animation
---

# 知识讲解动画

## 先排逐句分镜

按旁白或字幕的顺序逐句排表。一句只解释一个变化。写清主体从什么状态变成什么状态，以及这个变化如何解释当句的内容。画面文字只留关键短语、数字或必要的标注。

| 句 ID / 旁白 | 起止秒数 | 观众要看懂什么 | 主体与动作 | 屏上大字 | 屏上小字 |
| --- | --- | --- | --- | --- | --- |
| 1 / 体积变大了，质量并没有增加。 | 0.0–3.0 | 同样的物质占了更大空间 | 同一组圆点由紧凑排列向外拉开，点数保持不变 | 体积变大 | 无额外标注，由合成层显示旁白字幕 |

有句级配音时间戳时沿用它。每帧最多呈现 **1 个主角、1 处大字、2 处小字**。合成层的字幕出现时占用一处小字，动画层不要再放整句旁白。检查句子交界处，上一句的文字还在时也要计入本帧。

## 时间轴

- `L` 是宿主从配音时间轴注入的只读句子数组。索引从 0 开始，`start` 和 `end` 都是相对于整条动画的秒数。
- 句内事件用 `L[i].start + 偏移秒数` 定位。用本句的 `end` 限制动作结束，时间跟着实测配音走。不要把提示中的示例秒数抄进代码。
- `L[i].scene_end` 是本场景结束时间（可能含配音后的补静音）。计算当前句和动作进度时处理句间空隙与首尾。空隙保留已讲完的图解或完成转场，进入下一句时再改变主体或标注。

## 工程契约

- `render(t)` 接收以秒为单位的时间，返回该帧的画面状态。相同的 `t` 和固定输入始终得到相同结果。由宿主把结果应用到画面。
- 位置、透明度和可见性用 `t`、关键帧与插值计算。禁止用 CSS `transition`、`animation`，禁止随机数、系统时钟，以及 `setTimeout`、`setInterval`、`requestAnimationFrame` 驱动画面。帧之间不累计位置或修改共享状态。
- 在同一渲染环境加载完字体后，截取同一个 `t` 的画面，再跳到另一个时刻并跳回。逐像素对比两次截图。

## 固定主题

使用项目现有 HTML 模板的配色和字体。生成的动画只引用这些值，任何镜头都不改色值或字体。

- 配色：底色 `#eaf5f7`，正文 `#183740`，辅助轮廓 `#86afb5`，填充 `#c4e8eb`，线条 `#34808b`，强调 `#146777`，次要元素 `#587d85`。
- 字体：`"PingFang SC", "Noto Sans CJK SC", "Hiragino Sans GB", sans-serif`。

参考 [Lead 知识讲解动画的逐句分镜和信息预算](https://github.com/AzenYes/leaderai-media-toolkit/blob/main/skills/lead-knowledge-animation/SKILL.md#4-逐句分镜写进-workfilmmd)和[工程契约](https://github.com/AzenYes/leaderai-media-toolkit/blob/main/skills/lead-knowledge-animation/references/工程契约.md)。
