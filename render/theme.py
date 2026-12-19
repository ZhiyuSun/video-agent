"""知识动画的全片视觉主题，由规划层确定并在渲染期间固定。"""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator


HexColor = Annotated[str, StringConstraints(pattern=r"^#[0-9a-fA-F]{6}$")]


class AnimationPalette(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    paper: HexColor = Field(description="全片背景色，可以是浅色、暖色或深色")
    ink: HexColor = Field(description="正文及主要前景色，与背景有足够对比")
    guide: HexColor = Field(description="辅助轮廓和参考线")
    fill: HexColor = Field(description="图形的主要填充色")
    line: HexColor = Field(description="主体线条色")
    accent: HexColor = Field(description="主强调色")
    muted: HexColor = Field(description="次要元素和说明文字")
    accent2: HexColor | None = Field(default=None, description="可选的第二强调色，用于区分或比较")

    @model_validator(mode="after")
    def readable_text(self) -> "AnimationPalette":
        def luminance(color: str) -> float:
            channels = [int(color[index:index + 2], 16) / 255 for index in (1, 3, 5)]
            linear = [value / 12.92 if value <= 0.04045 else ((value + 0.055) / 1.055) ** 2.4
                      for value in channels]
            return sum(value * weight for value, weight in zip(linear, (0.2126, 0.7152, 0.0722)))

        dark, light = sorted((luminance(self.ink), luminance(self.paper)))
        if (light + 0.05) / (dark + 0.05) < 4.5:
            raise ValueError("ink 与 paper 的正文对比度须至少为 4.5:1，请调整前景或背景色")
        return self


class AnimationTheme(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, str_strip_whitespace=True)

    colors: AnimationPalette
    font: Literal["sans", "serif"] = Field(description="按主题选择无衬线或衬线中文字体")
    style: str = Field(min_length=1, max_length=200, description="全片视觉风格、图形语言和色彩使用意图")
