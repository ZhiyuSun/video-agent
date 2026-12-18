"""从已有配音记录构建动画的全局时间轴。"""

import re
from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal
from pathlib import Path

from runtime.redaction import run_redactor
from toolkit.artifacts import read_shot_manifest, write_run_record
from toolkit.composition import voice_sentence_cues
from tools.ffmpeg import FFmpeg, FFmpegError, SubtitleCue

_SENTENCE_END = re.compile(r"(?<=[。！？；!?;])(?![。！？；!?;])")


@dataclass(frozen=True)
class Timeline:
    lines: tuple[SubtitleCue, ...]
    tracks: list[tuple[Path, Decimal]]

    @property
    def duration(self) -> Decimal:
        return sum((duration for _, duration in self.tracks), Decimal(0))


def prepare_timeline(renderer: FFmpeg, count: int) -> Timeline:
    run = renderer.run_dir
    if count not in (3, 4):
        raise FFmpegError("句数必须为 3 或 4")
    voices = sorted(read_shot_manifest(renderer.path_in_run(run / "voice.json")), key=lambda row: row["shot"])
    lines: list[SubtitleCue] = []
    tracks: list[tuple[Path, Decimal]] = []
    sources = []
    offset = Decimal(0)
    for expected_shot, voice in enumerate(voices, start=1):
        shot = voice["shot"]
        if shot != expected_shot or voice["status"] not in {"success", "cached"} or not voice.get("narration"):
            raise FFmpegError(f"第 {expected_shot} 镜缺少已完成的配音")
        audio = renderer.path_in_run(run / "audio" / f"shot_{shot:02d}.mp3")
        info = renderer.probe(audio)
        if not info.has_audio:
            raise FFmpegError(f"{audio.name} 缺少音频流")
        track_duration = info.duration.quantize(Decimal("0.001"), rounding=ROUND_CEILING)
        cues = voice_sentence_cues(voice.get("subtitles"))
        if cues:
            source = "minimax"
            cues = tuple(SubtitleCue(cue.text, cue.start, min(cue.end, info.duration)) for cue in cues)
            if any(not 0 <= cue.start < cue.end or (i and cues[i - 1].end > cue.start)
                   for i, cue in enumerate(cues)):
                raise FFmpegError(f"第 {shot} 镜的句级配音时间戳有重叠或超出音频")
        else:
            text = run_redactor()(voice["narration"]).strip()
            if len([part for part in _SENTENCE_END.split(text) if part.strip()]) != 1:
                raise FFmpegError(f"第 {shot} 镜有多句旁白，须先取得句级配音时间戳")
            # 一句一文件的旧产物，句子范围可以直接从实测 MP3 恢复。
            source = "shot_audio"
            cues = (SubtitleCue(text, Decimal(0), info.duration),)

        selected = cues[:count - len(lines)]
        for cue in selected:
            lines.append(SubtitleCue(cue.text, offset + cue.start, offset + cue.end))
            sources.append({"shot": shot, "source": source})
        duration = track_duration if len(selected) == len(cues) else selected[-1].end
        tracks.append((audio, duration))
        offset += duration
        if len(lines) == count:
            break
    if len(lines) != count:
        raise FFmpegError(f"只找到 {len(lines)} 句已完成的配音，需要 {count} 句")
    timeline = Timeline(tuple(lines), tracks)
    write_run_record(renderer.path_in_run(run / "timeline.json"), {
        "duration": float(timeline.duration),
        "lines": [{**row, **source} for row, source in zip(timeline_rows(timeline), sources, strict=True)],
    })
    return timeline


def timeline_rows(timeline: Timeline) -> list[dict]:
    return [{"id": i, "start": float(cue.start), "end": float(cue.end), "text": cue.text}
            for i, cue in enumerate(timeline.lines)]
