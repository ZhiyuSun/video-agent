"""将本地图片、音频和字幕渲染成可拼接的 MP4 片段。"""

import json
import os
import re
import shutil
import signal
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from time import monotonic

from PIL import Image, ImageDraw, ImageFont

FPS = 25
WIDTH = 1280
HEIGHT = 720
_DURATION_TOLERANCE = Decimal("0.3")
_CJK_FONT_PATHS = (
    Path("/System/Library/Fonts/Hiragino Sans GB.ttc"),
    Path("/System/Library/Fonts/STHeiti Medium.ttc"),
    Path("/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc"),
    Path("/usr/share/fonts/noto-cjk/NotoSansCJK-Regular.ttc"),
    Path("C:/Windows/Fonts/msyh.ttc"),
)


class FFmpegError(Exception):
    """合成命令或产物校验失败。"""


class FFmpegTimeout(FFmpegError):
    """子进程或整次合成达到时限。"""


class RunPathError(FFmpegError):
    """文件路径不属于当前运行目录。"""


def resolve_run_path(run_dir: Path, path: Path) -> Path:
    resolved = path.resolve()
    if resolved == run_dir or not resolved.is_relative_to(run_dir):
        raise RunPathError(f"路径必须位于运行目录内：{path}")
    return resolved


@dataclass(frozen=True)
class MediaInfo:
    duration: Decimal
    has_video: bool
    has_audio: bool


@dataclass(frozen=True)
class Segment:
    path: Path
    duration: Decimal


def find_cjk_font() -> Path | None:
    return next((path for path in _CJK_FONT_PATHS if path.is_file()), None)


def _wrap_text(text: str, *, draw: ImageDraw.ImageDraw, font: ImageFont.FreeTypeFont) -> str:
    lines = []
    line = ""
    for char in text:
        if line and draw.textlength(line + char, font=font) > WIDTH - 160:
            lines.append(line.rstrip())
            line = char.lstrip()
        else:
            line += char
    lines.append(line)
    return "\n".join(lines)


def _subtitle_png(text: str, *, path: Path, font_path: Path) -> None:
    with Image.new("RGBA", (WIDTH, HEIGHT)) as overlay:
        draw = ImageDraw.Draw(overlay)
        # 文字仅交给 Pillow 字体渲染，FFmpeg 只接收透明 PNG。
        subtitle = " ".join(text.split())
        for size in (44, 36, 30, 24, 18, 14):
            font = ImageFont.truetype(str(font_path), size)
            wrapped = _wrap_text(subtitle, draw=draw, font=font)
            box = draw.multiline_textbbox((0, 0), wrapped, font=font, spacing=8, stroke_width=2)
            if box[3] - box[1] <= HEIGHT - 120:
                break
        else:
            raise FFmpegError("字幕无法完整放入画面")

        x = (WIDTH - (box[2] - box[0])) / 2 - box[0]
        y = HEIGHT - 54 - box[3]
        draw.multiline_text(
            (x, y), wrapped, align="center", font=font, spacing=8,
            fill="white", stroke_width=2, stroke_fill="black",
        )
        overlay.save(path, format="PNG")


def _run_process(argv: list[str], *, timeout: float) -> subprocess.CompletedProcess[str]:
    if os.name != "posix":
        # Windows 保留原有的直接子进程超时行为。
        return subprocess.run(argv, timeout=timeout, capture_output=True, text=True, stdin=subprocess.DEVNULL)

    with subprocess.Popen(
        argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        text=True, start_new_session=True,
    ) as process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except BaseException:
            # 新会话的组 ID 就是子进程 PID。即使组长已退出，组内仍可能有后代。
            try:
                os.killpg(process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            finally:
                process.wait()
            raise
        return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)


class FFmpeg:
    def __init__(
        self,
        run_dir: Path,
        *,
        font_path: Path | None = None,
        runner: Callable[..., subprocess.CompletedProcess[str]] = _run_process,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self.run_dir = run_dir.resolve(strict=True)
        self._font_path = font_path
        self._runner = runner
        self.clock = clock

    def path_in_run(self, path: Path) -> Path:
        return resolve_run_path(self.run_dir, path)

    def check_requirements(self) -> None:
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            raise FFmpegError("请安装 FFmpeg 和 ffprobe")
        font = self._subtitle_font()
        try:
            ImageFont.truetype(str(font), 44)
        except OSError as exc:
            raise FFmpegError(f"无法加载字幕字体：{font}") from exc

    def _subtitle_font(self) -> Path:
        font = self._font_path if self._font_path is not None else find_cjk_font()
        if font is None or not font.is_file():
            raise FFmpegError("找不到 CJK 字体，请用 --font 指定字体文件")
        return font

    def time_remaining(self, deadline: float) -> float:
        remaining = deadline - self.clock()
        if remaining <= 0:
            raise FFmpegTimeout("合成总时限已用完")
        return remaining

    def _run(self, argv: list[str], *, timeout: float, deadline: float | None = None) -> str:
        if deadline is not None:
            timeout = min(timeout, self.time_remaining(deadline))
        try:
            completed = self._runner(argv, timeout=timeout)
            completed.check_returncode()
        except subprocess.TimeoutExpired as exc:
            raise FFmpegTimeout(f"{argv[0]} 超时（{timeout:g} 秒）") from exc
        except subprocess.CalledProcessError as exc:
            detail = (exc.stderr or "").strip()[-1000:]
            raise FFmpegError(f"{argv[0]} 退出码 {exc.returncode}：{detail}") from exc
        except OSError as exc:
            raise FFmpegError(f"无法执行 {argv[0]}：{exc.strerror or exc}") from exc
        return completed.stdout

    def probe(self, path: Path, *, deadline: float | None = None) -> MediaInfo:
        source = self.path_in_run(path)
        raw = self._run([
            "ffprobe", "-v", "error", "-protocol_whitelist", "file",
            "-show_entries", "format=duration:stream=codec_type", "-of", "json", "-i", str(source),
        ], timeout=15, deadline=deadline)
        try:
            body = json.loads(raw)
            duration = Decimal(str(body["format"]["duration"]))
            stream_types = {stream["codec_type"] for stream in body["streams"]}
        except (ValueError, KeyError, TypeError, InvalidOperation) as exc:
            raise FFmpegError(f"无法读取媒体时长或流信息：{source.name}") from exc
        if not duration.is_finite() or duration <= 0:
            raise FFmpegError(f"无效的媒体时长：{source.name}")
        return MediaInfo(duration, "video" in stream_types, "audio" in stream_types)

    def render_segment(
        self,
        *,
        image_path: Path,
        audio_path: Path,
        duration: Decimal,
        subtitle: str,
        output_path: Path,
        deadline: float | None = None,
    ) -> Segment:
        output = self.path_in_run(output_path)
        image = self.path_in_run(image_path)
        audio = self.path_in_run(audio_path)
        if not duration.is_finite() or duration <= 0:
            raise FFmpegError("镜头时长必须是正数")

        # 向上取整到整帧，避免最后一帧早于旁白结束。
        frames = int((duration * FPS).to_integral_value(rounding=ROUND_CEILING))
        render_duration = Decimal(frames) / FPS
        filters = (
            f"[0:v]scale={WIDTH * 4}:{HEIGHT * 4}:force_original_aspect_ratio=increase,"
            f"crop={WIDTH * 4}:{HEIGHT * 4},setsar=1,"
            f"zoompan=z='1+0.10*on/{max(frames - 1, 1)}':x='iw/2-iw/zoom/2':"
            f"y='ih/2-ih/zoom/2':d={frames}:s={WIDTH}x{HEIGHT}:fps={FPS}[scene];"
            "[scene][2:v]overlay=repeatlast=1[v]"
        )
        with TemporaryDirectory(prefix=".shot-", dir=self.run_dir) as scratch:
            subtitle_path = Path(scratch) / "caption.png"
            candidate = Path(scratch) / "shot.mp4"
            _subtitle_png(subtitle, path=subtitle_path, font_path=self._subtitle_font())
            self._run([
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                "-protocol_whitelist", "file", "-f", "image2", "-pattern_type", "none", "-i", str(image),
                "-protocol_whitelist", "file", "-f", "mp3", "-i", str(audio),
                "-protocol_whitelist", "file", "-f", "image2", "-pattern_type", "none", "-i", str(subtitle_path),
                "-filter_complex", filters, "-map", "[v]", "-map", "1:a:0", "-af", "apad",
                "-t", str(render_duration), "-c:v", "libx264", "-preset", "fast",
                "-pix_fmt", "yuv420p", "-r", str(FPS),
                "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2",
                "-f", "mp4", str(candidate),
            ], timeout=120, deadline=deadline)
            candidate.replace(output)
        return Segment(output, render_duration)

    def concat(self, segments: list[Segment], *, output_path: Path, deadline: float | None = None) -> None:
        output = self.path_in_run(output_path)
        if not segments:
            raise FFmpegError("没有可拼接的片段")
        paths = [self.path_in_run(segment.path) for segment in segments]
        parent = paths[0].parent
        if any(path.parent != parent or not re.fullmatch(r"[A-Za-z0-9_-]+\.mp4", path.name) for path in paths):
            raise FFmpegError("拼接片段须位于同一目录，且使用安全的 MP4 文件名")
        with NamedTemporaryFile(
            dir=parent, prefix=".concat-", suffix=".ffconcat", mode="w", encoding="utf-8", delete=False,
        ) as file:
            manifest = Path(file.name)
            try:
                file.write("ffconcat version 1.0\n")
                for path, segment in zip(paths, segments, strict=True):
                    if not segment.duration.is_finite() or segment.duration <= 0:
                        raise FFmpegError("拼接片段时长必须是正数")
                    file.write(f"file {path.name}\nduration {segment.duration:f}\n")
                file.close()
                self._run([
                    "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                    "-protocol_whitelist", "file", "-f", "concat", "-safe", "1", "-i", str(manifest),
                    "-map", "0:v:0", "-map", "0:a:0", "-c", "copy",
                    "-movflags", "+faststart", "-f", "mp4", str(output),
                ], timeout=120, deadline=deadline)
            finally:
                manifest.unlink(missing_ok=True)

    def verify_final(self, path: Path, *, expected_duration: Decimal, deadline: float | None = None) -> MediaInfo:
        info = self.probe(path, deadline=deadline)
        if not (info.has_video and info.has_audio):
            raise FFmpegError("成片必须同时包含视频流和音频流")
        if abs(info.duration - expected_duration) > _DURATION_TOLERANCE:
            raise FFmpegError(f"成片时长 {info.duration} 秒，与渲染计划 {expected_duration} 秒相差超过 0.3 秒")
        return info
