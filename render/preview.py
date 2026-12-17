"""逐帧渲染 10 秒 HTML 动画，复用指定镜头的配音和字幕。"""

import argparse
import hashlib
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from PIL import Image

from runtime.redaction import run_redactor
from toolkit.artifacts import read_shot_manifest
from toolkit.composition import voice_sentence_cues
from tools.ffmpeg import HEIGHT, WIDTH, FFmpeg, FFmpegError, Segment

FPS = 30
SECONDS = 10
SAMPLE_SECONDS = 3
TEMPLATE = Path(__file__).with_name("scene.html")


def _capture_frames(directory: Path, title: str) -> str:
    try:
        from playwright.sync_api import Error as PlaywrightError, sync_playwright
    except ModuleNotFoundError as exc:
        if exc.name != "playwright":
            raise
        raise FFmpegError("请先安装 requirements-render.txt 和 Playwright Chromium") from exc

    try:
        with sync_playwright() as playwright:
            # 增量栅格化可能复用上一帧的抗锯齿像素，逐帧重新栅格化才能任意跳帧。
            browser = playwright.chromium.launch(args=["--disable-partial-raster"])
            try:
                page = browser.new_page(
                    viewport={"width": WIDTH, "height": HEIGHT}, device_scale_factor=1, offline=True,
                )
                page.goto(TEMPLATE.as_uri())
                page.locator("#heading").evaluate("(el, title) => { el.textContent = title; }", title)
                page.evaluate("() => document.fonts.ready.then(() => true)")

                for index in range(FPS * SECONDS):
                    page.evaluate("t => paint(t)", index / FPS)
                    page.screenshot(path=directory / f"frame-{index:06d}.png")

                # 从最后一帧跳回采样点，验证同一时间不受先前画面影响。
                page.evaluate("t => paint(t)", SAMPLE_SECONDS)
                repeated = page.screenshot()
            finally:
                browser.close()
    except PlaywrightError as exc:
        raise FFmpegError(f"Chromium 逐帧渲染失败：{exc}") from exc

    first = directory / f"frame-{SAMPLE_SECONDS * FPS:06d}.png"
    with Image.open(first) as a, Image.open(BytesIO(repeated)) as b:
        pixels = a.convert("RGBA").tobytes()
        if a.size != b.size or pixels != b.convert("RGBA").tobytes():
            raise FFmpegError(f"t={SAMPLE_SECONDS} 秒重复渲染的像素不一致")
    return hashlib.sha256(pixels).hexdigest()


def render_preview(run_dir: Path, *, shot: int, title: str) -> tuple[Segment, str]:
    renderer = FFmpeg(run_dir)
    renderer.check_requirements()
    manifest = renderer.path_in_run(renderer.run_dir / "voice.json")
    voice = next((row for row in read_shot_manifest(manifest)
                  if row["shot"] == shot and row["status"] in {"success", "cached"}), None)
    if voice is None or not voice.get("narration"):
        raise FFmpegError(f"voice.json 缺少第 {shot} 镜的可用配音记录")

    audio = renderer.path_in_run(renderer.run_dir / "audio" / f"shot_{shot:02d}.mp3")
    if not audio.is_file():
        raise FFmpegError(f"找不到第 {shot} 镜的配音：{audio.name}")
    output = renderer.run_dir / "html-preview.mp4"
    with TemporaryDirectory(prefix=".html-frames-", dir=renderer.run_dir) as scratch:
        directory = Path(scratch)
        pixel_hash = _capture_frames(directory, title)
        segment = renderer.render_frame_sequence(
            directory=directory, frame_count=FPS * SECONDS, fps=FPS, audio_path=audio,
            subtitle=run_redactor()(voice["narration"]), output_path=output,
            sentence_cues=voice_sentence_cues(voice.get("subtitles")),
        )
    return segment, pixel_hash


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("--shot", type=int, required=True)
    parser.add_argument("--title", default="水结冰，密度为何下降？")
    args = parser.parse_args()
    if args.shot < 1:
        parser.error("--shot 必须是正整数")
    try:
        segment, pixel_hash = render_preview(args.run_dir, shot=args.shot, title=args.title)
    except (FFmpegError, FileNotFoundError) as exc:
        parser.exit(1, f"{exc}\n")
    print(f"{segment.path} | {segment.duration:.3f} 秒 | {FPS} fps | 字幕时间来源：{segment.subtitle_timing}")
    print(f"t={SAMPLE_SECONDS} 秒的两次渲染像素一致，RGBA SHA-256：{pixel_hash}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
