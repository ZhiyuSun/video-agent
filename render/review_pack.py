"""从经过校验的浏览器动画直接抽取句内帧与转场帧。"""

from dataclasses import dataclass
from decimal import Decimal
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

from render.browser import AnimationPage, animation_page
from render.theme import AnimationTheme
from tools.ffmpeg import find_cjk_font, resolve_run_path


@dataclass(frozen=True)
class ReviewImage:
    path: Path
    label: str


def sentence_times(start: Decimal, end: Decimal) -> list[Decimal]:
    count = int((end - start) / Decimal(".5"))
    return [start + Decimal(".5") * i for i in range(count + 1) if start + Decimal(".5") * i < end]


def boundary_times(boundary: Decimal, duration: Decimal) -> list[Decimal]:
    return [boundary + Decimal(i) / 10 for i in range(-6, 7)
            if 0 <= boundary + Decimal(i) / 10 < duration]


def _sheet(page: AnimationPage, times: list[Decimal], path: Path, *, columns: int, width: int) -> None:
    height = width * 9 // 16
    gap, label = 5, 27
    rows = (len(times) + columns - 1) // columns
    font_path = find_cjk_font()
    font = ImageFont.truetype(str(font_path), 18) if font_path else ImageFont.load_default(size=18)
    with Image.new("RGB", (columns * (width + gap) + gap, rows * (height + label + gap) + gap), "#f2f2f2") as sheet:
        draw = ImageDraw.Draw(sheet)
        for i, t in enumerate(times):
            x, y = gap + (i % columns) * (width + gap), gap + (i // columns) * (height + label + gap)
            with Image.open(BytesIO(page.frame(float(t)))) as frame:
                sheet.paste(frame.convert("RGB").resize((width, height), Image.Resampling.LANCZOS), (x, y))
            draw.text((x + 5, y + height + 3), f"{t:.3f}s", font=font, fill="#222222")
        sheet.save(path, format="JPEG", quality=90)


def build_review_pack(run: Path, *, round_number: int, body: str, lines: list[dict], duration: Decimal,
                      theme: AnimationTheme | None = None) -> list[ReviewImage]:
    directory = resolve_run_path(run, run / "review" / f"r{round_number}")
    directory.mkdir(parents=True, exist_ok=True)
    images = []
    with animation_page(body, lines, theme=theme) as page:
        page.restart()
        for row in lines:
            line_id = row["id"]
            times = sentence_times(Decimal(str(row["start"])), Decimal(str(row.get("scene_end", row["end"]))))
            path = resolve_run_path(run, directory / f"line-{line_id:02d}.jpg")
            _sheet(page, times, path, columns=4, width=384)
            images.append(ReviewImage(path, f"句 ID {line_id}，每 0.5 秒，从左到右再向下"))
        for previous, current in zip(lines, lines[1:]):
            boundary = Decimal(str(current["start"]))
            times = boundary_times(boundary, duration)
            path = resolve_run_path(run, directory / f"boundary-{previous['id']:02d}-{current['id']:02d}.jpg")
            _sheet(page, times, path, columns=7, width=240)
            images.append(ReviewImage(path, f"句 ID {previous['id']}→{current['id']}，交界 {boundary}s，每 0.1 秒"))
    return images
