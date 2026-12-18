"""将本地图片、音频和字幕渲染成可拼接的 MP4 片段。"""

import json
import os
import re
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from time import monotonic

from PIL import Image, ImageDraw, ImageFont

from tools.process import kill_process_group

FPS = 25
WIDTH = 1280
HEIGHT = 720
_SUBTITLE_SIZE = 40
_SUBTITLE_WIDTH = WIDTH - 160
_FADE_SECONDS = Decimal("0.3")
TARGET_LUFS = -14
_BGM_OFFSET_LU = Decimal(18)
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
class SubtitleCue:
    text: str
    start: Decimal
    end: Decimal


@dataclass(frozen=True)
class Segment:
    path: Path
    duration: Decimal
    motion: str = ""
    subtitles: tuple[SubtitleCue, ...] = ()
    subtitle_timing: str = "estimated"


def find_cjk_font() -> Path | None:
    return next((path for path in _CJK_FONT_PATHS if path.is_file()), None)


def _split_at(text: str, punctuation: str) -> list[str]:
    return [part.strip() for part in re.split(f"(?<=[{punctuation}])(?![{punctuation}])", text) if part.strip()]


def _caption_lines(sentence: str, font: ImageFont.FreeTypeFont) -> list[str]:
    if font.getlength(sentence) <= _SUBTITLE_WIDTH:
        return [sentence]
    lines = []
    for clause in _split_at(sentence, "，,、"):
        start = 0
        for end in range(1, len(clause) + 1):
            if end > start + 1 and font.getlength(clause[start:end]) > _SUBTITLE_WIDTH:
                lines.append(clause[start:end - 1].strip())
                start = end - 1
        lines.append(clause[start:].strip())
    return [line for line in lines if line]


def _caption_cues(
    text: str, audio_duration: Decimal, font: ImageFont.FreeTypeFont,
    sentence_cues: tuple[SubtitleCue, ...],
) -> tuple[tuple[SubtitleCue, ...], str]:
    def lines_for(text: str) -> list[str]:
        sentences = _split_at(" ".join(text.split()), "。！？；!?;")
        return [line for sentence in sentences for line in _caption_lines(sentence, font)]

    def allocate(lines: list[str], start: Decimal, end: Decimal) -> list[SubtitleCue]:
        chars = sum(map(len, lines))
        cues = []
        elapsed = 0
        for line in lines:
            before = elapsed
            elapsed += len(line)
            cues.append(SubtitleCue(line, start + (end - start) * before / chars,
                                    start + (end - start) * elapsed / chars))
        return cues

    if sentence_cues:
        lines = [lines_for(sentence.text) for sentence in sentence_cues]
        cues = tuple(
            cue for sentence, pieces in zip(sentence_cues, lines, strict=True)
            for cue in allocate(pieces, sentence.start, min(sentence.end, audio_duration))
        )
        if all(lines) and all(Decimal(0) <= cue.start < cue.end <= audio_duration
                        and (i == 0 or cues[i - 1].end <= cue.start) for i, cue in enumerate(cues)):
            return cues, "minimax" if len(cues) == len(sentence_cues) else "hybrid"
    return tuple(allocate(lines_for(text), Decimal(0), audio_duration)), "estimated"


def _subtitle_png(text: str, *, path: Path, font: ImageFont.FreeTypeFont) -> None:
    with Image.new("RGBA", (WIDTH, HEIGHT)) as overlay:
        draw = ImageDraw.Draw(overlay)
        # 文字仅交给 Pillow 字体渲染，FFmpeg 只接收透明 PNG。
        draw.rectangle((0, HEIGHT - 108, WIDTH, HEIGHT - 35), fill=(0, 0, 0, 164))
        draw.text((WIDTH / 2, HEIGHT - 72), text, anchor="mm", font=font, fill="white",
                  stroke_width=1, stroke_fill="black")
        overlay.save(path, format="PNG")


def _write_clip_caption_track(
    directory: Path, cues: tuple[SubtitleCue, ...], duration: Decimal, font: ImageFont.FreeTypeFont,
) -> Path:
    # 字幕变化点对齐成片帧。空隙使用透明帧，整条字幕只占一个 overlay 输入。
    def frame_at(time: Decimal) -> int:
        return int((time * FPS).to_integral_value(rounding=ROUND_CEILING))

    blank = "blank.png"
    with Image.new("RGBA", (WIDTH, HEIGHT)) as image:
        image.save(directory / blank)
    lines = ["ffconcat version 1.0"]

    def add_span(filename: str, frames: int) -> None:
        if frames > 0:
            lines.extend((f"file {filename}", f"duration {Decimal(frames) / FPS:f}"))

    position = 0
    for number, cue in enumerate(cues):
        first, last = frame_at(cue.start), frame_at(cue.end)
        if first == last:
            continue
        add_span(blank, first - position)
        name = f"caption-{number}.png"
        _subtitle_png(cue.text, path=directory / name, font=font)
        add_span(name, last - first)
        position = last
    add_span(blank, frame_at(duration) - position)
    lines.append(f"file {blank}")
    timeline = directory / "captions.ffconcat"
    timeline.write_text("\n".join(lines) + "\n", encoding="ascii")
    return timeline


def _shot_camera(shot: int, diagram: bool, frames: int) -> tuple[str, str]:
    progress = f"on/{max(frames - 1, 1)}"
    center_x, center_y = "(iw-iw/zoom)/2", "(ih-ih/zoom)/2"
    scale = f"scale={WIDTH * 4}:{HEIGHT * 4}:force_original_aspect_ratio=increase,crop={WIDTH * 4}:{HEIGHT * 4}"
    if diagram:
        # 留出边缘余量，轻推到末帧仍保住完整的示意图。相邻示意图交替取焦位置。
        scale = (f"scale={WIDTH * 4 * 96 // 100}:{HEIGHT * 4 * 96 // 100}:force_original_aspect_ratio=decrease,"
                 f"pad={WIDTH * 4}:{HEIGHT * 4}:(ow-iw)/2:(oh-ih)/2")
        name, amount, anchor = (
            ("diagram_push_left", "0.016", "0.42") if shot % 2 else ("diagram_push_right", "0.030", "0.58")
        )
        zoom, x = f"1+{amount}*{progress}", f"(iw-iw/zoom)*{anchor}"
    else:
        name, zoom, x = (
            ("push_in", f"1+0.10*{progress}", center_x),
            ("pull_out", f"1.10-0.10*{progress}", center_x),
            ("pan_left", "1.08", f"(iw-iw/zoom)*(1-{progress})"),
            ("pan_right", "1.08", f"(iw-iw/zoom)*{progress}"),
        )[(shot - 1) % 4]
    return name, (f"[0:v]{scale},setsar=1,zoompan=z='{zoom}':x='{x}':y='{center_y}':"
                  f"d={frames}:s={WIDTH}x{HEIGHT}:fps={FPS}[scene]")


def _fades(seconds: Decimal, *, audio: bool = False) -> str:
    fade = min(_FADE_SECONDS, seconds / 2)
    name = "afade" if audio else "fade"
    return f"{name}=t=in:st=0:d={fade:f},{name}=t=out:st={seconds - fade:f}:d={fade:f}"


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
            kill_process_group(process)
            raise
        return subprocess.CompletedProcess(argv, process.returncode, stdout, stderr)


class FFmpeg:
    def __init__(
        self,
        run_dir: Path,
        *,
        font_path: Path | None = None,
        bgm_path: Path | None = None,
        clip_input_formats: str | None = None,
        runner: Callable[..., subprocess.CompletedProcess[str]] = _run_process,
        clock: Callable[[], float] = monotonic,
    ) -> None:
        self.run_dir = run_dir.resolve(strict=True)
        self._font_path = font_path
        self._clip_input_args = ["-format_whitelist", clip_input_formats] if clip_input_formats else []
        self.bgm_path = self.path_in_run(bgm_path) if bgm_path is not None else None
        self._runner = runner
        self.clock = clock

    def path_in_run(self, path: Path) -> Path:
        return resolve_run_path(self.run_dir, path)

    def check_requirements(self) -> None:
        if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
            raise FFmpegError("请安装 FFmpeg 和 ffprobe")
        font = self._subtitle_font()
        try:
            ImageFont.truetype(str(font), _SUBTITLE_SIZE)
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

    def _run(
        self, argv: list[str], *, timeout: float, deadline: float | None = None, stderr: bool = False,
    ) -> str:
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
        return completed.stderr if stderr else completed.stdout

    def probe(self, path: Path, *, deadline: float | None = None) -> MediaInfo:
        return self._probe(self.path_in_run(path), deadline=deadline)

    def _probe(self, source: Path, *, deadline: float | None = None) -> MediaInfo:
        raw = self._run([
            "ffprobe", "-v", "error", "-protocol_whitelist", "file",
            *self._clip_input_args, "-show_entries", "format=duration:stream=codec_type",
            "-of", "json", "-i", str(source),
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

    def extract_clip_audio(self, video: Path, output_path: Path) -> None:
        # CLI 提供的视频允许在 run 外，FFmpeg 只能读取本地文件，输出仍受 run 边界约束。
        output = self.path_in_run(output_path)
        source = video.resolve(strict=True)
        if not source.is_file():
            raise FFmpegError("输入视频必须是本地普通文件")
        info = self._probe(source)
        if not info.has_video or not info.has_audio:
            raise FFmpegError("输入必须同时包含视频流和音频流")
        self._write_clip_wav(source, output, input_args=self._clip_input_args)

    def seek_clip_audio(self, audio: Path, output_path: Path, *, start: float) -> None:
        self._write_clip_wav(self.path_in_run(audio), self.path_in_run(output_path), start=start)

    def _write_clip_wav(
        self, source: Path, output: Path, *, start: float = 0, input_args: list[str] | None = None,
    ) -> None:
        with TemporaryDirectory(prefix=".clip-audio-", dir=output.parent) as scratch:
            candidate = Path(scratch) / "audio.wav"
            seek = ["-ss", f"{start:.6f}"] if start else []
            self._run([
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                "-protocol_whitelist", "file", *(input_args or []), *seek, "-i", str(source),
                "-map", "0:a:0", "-vn", "-map_metadata", "-1", "-ac", "1", "-ar", "16000",
                "-c:a", "pcm_s16le", "-f", "wav", str(candidate),
            ], timeout=300)
            candidate.replace(output)

    def render_clip(
        self, *, video: Path, start: Decimal, end: Decimal,
        sentence_cues: tuple[SubtitleCue, ...], output_path: Path,
        source_caption_height: int = 0,
    ) -> Segment:
        """精确截取本地视频，烧录相对时间的字幕，验收通过后发布。"""
        output = self.path_in_run(output_path)
        source = video.resolve(strict=True)
        if not source.is_file():
            raise FFmpegError("输入视频必须是本地普通文件")
        if not start.is_finite() or not end.is_finite() or not 0 <= start < end:
            raise FFmpegError("切片起止时间无效")
        if not 0 <= source_caption_height < HEIGHT:
            raise FFmpegError(f"原字幕遮挡高度必须在 0–{HEIGHT - 1} 像素")
        duration = end - start
        font = ImageFont.truetype(str(self._subtitle_font()), _SUBTITLE_SIZE)
        text = " ".join(cue.text for cue in sentence_cues)
        subtitles, timing = _caption_cues(text, duration, font, sentence_cues)
        if timing == "estimated":
            raise FFmpegError("切片需要合法的逐句字幕时间")

        with TemporaryDirectory(prefix=".clip-", dir=self.run_dir) as scratch:
            directory = Path(scratch)
            timeline = _write_clip_caption_track(directory, subtitles, duration, font)
            candidate = directory / "clip.mp4"
            mask = (
                f",drawbox=x=0:y=ih-{source_caption_height}:w=iw:h={source_caption_height}:color=black:t=fill"
                if source_caption_height else ""
            )
            self._run([
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                "-protocol_whitelist", "file", *self._clip_input_args,
                "-ss", format(start, "f"), "-i", str(source),
                "-protocol_whitelist", "file", "-f", "concat", "-safe", "1", "-i", str(timeline),
                "-filter_complex",
                f"[0:v]scale={WIDTH}:{HEIGHT}:force_original_aspect_ratio=decrease:force_divisible_by=2,"
                f"pad={WIDTH}:{HEIGHT}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={FPS}{mask}[base];"
                "[base][1:v]overlay[v]",
                "-map", "[v]", "-map", "0:a:0", "-map_metadata", "-1",
                "-t", format(duration, "f"), "-c:v", "libx264", "-preset", "veryfast",
                "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
                "-movflags", "+faststart", str(candidate),
            ], timeout=180)
            info = self.verify_final(candidate, expected_duration=duration)
            candidate.replace(output)
        return Segment(output, info.duration, subtitles=subtitles,
                       subtitle_timing="asr" if timing == "minimax" else "asr_split")

    def render_segment(
        self,
        *,
        image_path: Path,
        audio_path: Path,
        duration: Decimal,
        subtitle: str,
        output_path: Path,
        audio_duration: Decimal | None = None,
        shot: int = 1,
        diagram: bool = False,
        sentence_cues: tuple[SubtitleCue, ...] = (),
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
        if audio_duration is None:
            audio_duration = duration
        elif not audio_duration.is_finite() or not 0 < audio_duration <= duration:
            raise FFmpegError("配音时长必须为正且不超过镜头时长")
        motion, camera = _shot_camera(shot, diagram, frames)
        return self._encode_subtitled_segment(
            source_args=["-f", "image2", "-pattern_type", "none", "-i", str(image)],
            scene_filter=camera, audio=audio, output=output, duration=render_duration,
            audio_duration=audio_duration, subtitle=subtitle, sentence_cues=sentence_cues,
            fps=FPS, motion=motion, deadline=deadline,
        )

    def render_frame_sequence(
        self, *, directory: Path, frame_count: int, fps: int, audio_path: Path,
        subtitle: str, output_path: Path, sentence_cues: tuple[SubtitleCue, ...] = (),
    ) -> Segment:
        """把从 frame-000000.png 开始的序列与已有配音、字幕合成。"""
        output = self.path_in_run(output_path)
        source = self.path_in_run(directory)
        audio = self.path_in_run(audio_path)
        if frame_count <= 0 or fps <= 0:
            raise FFmpegError("帧数和帧率必须为正")
        duration = Decimal(frame_count) / fps
        info = self.probe(audio)
        if not info.has_audio or info.duration > duration:
            raise FFmpegError("配音必须包含音频流且不能长于画面")
        audio_format = {".mp3": "mp3", ".wav": "wav"}.get(audio.suffix)
        if audio_format is None:
            raise FFmpegError("帧序列配音必须是 MP3 或 WAV")
        return self._encode_subtitled_segment(
            source_args=[
                "-f", "image2", "-framerate", str(fps), "-start_number", "0",
                "-start_number_range", "1", "-i", str(source / "frame-%06d.png"),
            ],
            scene_filter="[0:v]setsar=1[scene]", audio=audio, output=output, duration=duration,
            audio_duration=info.duration, subtitle=subtitle, sentence_cues=sentence_cues,
            fps=fps, motion="html", audio_format=audio_format, verify_tolerance=Decimal("0.05"),
        )

    def join_narration(self, tracks: list[tuple[Path, Decimal]], output_path: Path) -> None:
        """按时间轴长度拼接本地配音，统一为 48 kHz 单声道 PCM。"""
        output = self.path_in_run(output_path)
        if not tracks or any(not duration.is_finite() or duration <= 0 for _, duration in tracks):
            raise FFmpegError("配音片段时长必须为正")
        argv = ["ffmpeg", "-v", "error", "-nostdin", "-y"]
        filters = []
        for index, (path, duration) in enumerate(tracks):
            argv.extend(["-protocol_whitelist", "file", "-f", "mp3", "-i", str(self.path_in_run(path))])
            seconds = format(duration, "f")
            filters.append(f"[{index}:a]aresample=48000,aformat=channel_layouts=mono,"
                           f"apad=whole_dur={seconds},atrim=duration={seconds},asetpts=PTS-STARTPTS[a{index}]")
        inputs = "".join(f"[a{i}]" for i in range(len(tracks)))
        filters.append(f"{inputs}concat=n={len(tracks)}:v=0:a=1[a]")
        self._run([*argv, "-filter_complex", ";".join(filters), "-map", "[a]", "-c:a", "pcm_s16le",
                   "-f", "wav", str(output)], timeout=60)

    def _encode_subtitled_segment(
        self, *, source_args: list[str], scene_filter: str, audio: Path, output: Path,
        duration: Decimal, audio_duration: Decimal, subtitle: str,
        sentence_cues: tuple[SubtitleCue, ...], fps: int, motion: str,
        deadline: float | None = None, verify_tolerance: Decimal | None = None, audio_format: str = "mp3",
    ) -> Segment:
        font = ImageFont.truetype(str(self._subtitle_font()), _SUBTITLE_SIZE)
        subtitles, timing = _caption_cues(subtitle, audio_duration, font, sentence_cues)
        filters = [scene_filter]
        previous = "scene"
        with TemporaryDirectory(prefix=".shot-", dir=self.run_dir) as scratch:
            candidate = Path(scratch) / "shot.mp4"
            argv = [
                "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
                "-protocol_whitelist", "file", *source_args,
                "-protocol_whitelist", "file", "-f", audio_format, "-i", str(audio),
            ]
            for number, cue in enumerate(subtitles):
                subtitle_path = Path(scratch) / f"caption-{number}.png"
                _subtitle_png(cue.text, path=subtitle_path, font=font)
                argv.extend(["-protocol_whitelist", "file", "-f", "image2", "-pattern_type", "none",
                             "-i", str(subtitle_path)])
                end = f"{cue.end:.6f}"
                label = f"caption{number}"
                filters.append(f"[{previous}][{number + 2}:v]overlay=repeatlast=1:"
                               f"enable='between(t,{cue.start:.6f},{end})*lt(t,{end})'[{label}]")
                previous = label
            filters.append(f"[{previous}]{_fades(duration)}[v]")
            self._run([*argv,
                "-filter_complex", ";".join(filters), "-map", "[v]", "-map", "1:a:0",
                "-af", f"{_fades(audio_duration, audio=True)},apad",
                "-t", str(duration), "-c:v", "libx264", "-preset", "fast",
                "-pix_fmt", "yuv420p", "-r", str(fps),
                "-c:a", "aac", "-b:a", "128k", "-ar", "48000", "-ac", "2",
                "-f", "mp4", str(candidate),
            ], timeout=120, deadline=deadline)
            if verify_tolerance is not None:
                duration = self.verify_final(
                    candidate, expected_duration=duration, tolerance=verify_tolerance, deadline=deadline,
                ).duration
            candidate.replace(output)
        return Segment(output, duration, motion, subtitles, timing)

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

    def verify_final(
        self, path: Path, *, expected_duration: Decimal, deadline: float | None = None,
        tolerance: Decimal = _DURATION_TOLERANCE,
    ) -> MediaInfo:
        info = self.probe(path, deadline=deadline)
        if not (info.has_video and info.has_audio):
            raise FFmpegError("成片必须同时包含视频流和音频流")
        if abs(info.duration - expected_duration) > tolerance:
            raise FFmpegError(f"成片时长 {info.duration} 秒，与渲染计划 {expected_duration} 秒相差超过 {tolerance} 秒")
        return info

    def _integrated_loudness(
        self, path: Path, duration: Decimal, *, loop: bool, deadline: float | None,
    ) -> Decimal:
        input_options = ["-stream_loop", "-1"] if loop else []
        stats = self._loudnorm_stats([
            "-protocol_whitelist", "file", *input_options,
            "-t", f"{duration:f}", "-i", str(path), "-map", "0:a:0",
            "-af", "aformat=channel_layouts=stereo,loudnorm=print_format=json",
        ], deadline=deadline)
        return stats["input_i"]

    def _loudnorm_stats(self, args: list[str], *, deadline: float | None) -> dict[str, Decimal]:
        log = self._run([
            "ffmpeg", "-hide_banner", "-nostdin", *args, "-f", "null", "-",
        ], timeout=120, deadline=deadline, stderr=True)
        keys = ("input_i", "input_lra", "input_tp", "input_thresh", "target_offset")
        try:
            result = json.loads(log[log.rfind("{"):log.rfind("}") + 1])
            return {key: Decimal(result[key]) for key in keys}
        except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
            raise FFmpegError("无法读取 loudnorm 音轨测量结果") from exc

    def master_audio(
        self, source: Path, *, output_path: Path, duration: Decimal, deadline: float | None = None,
    ) -> dict:
        source = self.path_in_run(source)
        output = self.path_in_run(output_path)
        normalizer = f"loudnorm=I={TARGET_LUFS}:TP=-1.5:LRA=11"
        inputs = ["-protocol_whitelist", "file", "-i", str(source)]
        mix = ""
        record: dict = {"target_lufs": TARGET_LUFS, "bgm": None}
        if self.bgm_path is not None:
            bgm = self.bgm_path
            if not bgm.is_file():
                raise FFmpegError("找不到 BGM 音频文件")
            narration = self._integrated_loudness(source, duration, loop=False, deadline=deadline)
            music = self._integrated_loudness(bgm, duration, loop=True, deadline=deadline)
            gain = narration - music - _BGM_OFFSET_LU if narration.is_finite() and music.is_finite() else -_BGM_OFFSET_LU
            record["bgm"] = {"path": bgm.relative_to(self.run_dir).as_posix(), "gain_db": float(gain)}
            inputs.extend(["-protocol_whitelist", "file", "-stream_loop", "-1", "-i", str(bgm)])
            mix = (
                f"[1:a:0]atrim=duration={duration:f},aformat=channel_layouts=stereo,volume={gain:f}dB,"
                f"{_fades(duration, audio=True)}[music];"
                "[0:a:0][music]amix=inputs=2:duration=first:normalize=0,"
            )

        def audio_filters(options: str) -> list[str]:
            if mix:
                return ["-filter_complex", f"{mix}{options}[master]", "-map", "[master]"]
            return ["-af", options, "-map", "0:a:0"]

        # 先测整片混音，再用测得的参数做一次最终标准化。无声片段没有可用的增益。
        stats = self._loudnorm_stats([
            *inputs, *audio_filters(f"{normalizer}:print_format=json"), "-t", f"{duration:f}",
        ], deadline=deadline)
        if all(value.is_finite() for value in stats.values()):
            normalizer += (
                f":measured_I={stats['input_i']:f}:measured_LRA={stats['input_lra']:f}"
                f":measured_TP={stats['input_tp']:f}:measured_thresh={stats['input_thresh']:f}"
                f":offset={stats['target_offset']:f}"
            )
        self._run([
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
            *inputs, "-map", "0:v:0", *audio_filters(normalizer), "-c:v", "copy",
            "-c:a", "aac", "-b:a", "192k", "-ar", "48000", "-ac", "2",
            "-t", f"{duration:f}", "-movflags", "+faststart", "-f", "mp4", str(output),
        ], timeout=120, deadline=deadline)
        return record
