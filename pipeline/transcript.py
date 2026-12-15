"""校验转写产物、持久化续跑进度并按音频内容复用缓存。"""

import hashlib
import json
import math
import wave
from collections.abc import Iterable
from pathlib import Path
from typing import Protocol

from opencc import OpenCC
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator

from runtime.events import RunEventLog, read_complete_jsonl
from runtime.trace import span
from toolkit.artifacts import write_atomic, write_run_record
from toolkit.audit import open_audit
from toolkit.cache import CACHE_ROOT, cache_key
from tools.asr import SpeechSpan, transcribe_local
from tools.ffmpeg import FFmpeg


class Transcriber(Protocol):
    def __call__(self, audio: Path, *, model: str, language: str) -> Iterable[SpeechSpan]: ...


class TranscriptSegment(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True, allow_inf_nan=False)

    id: int = Field(ge=0)
    start: float = Field(ge=0)
    end: float = Field(gt=0)
    text: str = Field(min_length=1)

    @model_validator(mode="after")
    def check_duration(self) -> "TranscriptSegment":
        if self.start >= self.end:
            raise ValueError("字幕开始时间必须小于结束时间")
        return self


class Transcript(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    audio_sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    model: str = Field(min_length=1)
    language: str = Field(min_length=1)
    segments: list[TranscriptSegment]

    @model_validator(mode="after")
    def check_timeline(self) -> "Transcript":
        previous_end = 0.0
        for index, segment in enumerate(self.segments):
            if segment.id != index or segment.start < previous_end:
                raise ValueError("字幕 ID 必须从 0 连续递增，时间不得重叠")
            previous_end = segment.end
        return self


def source_identity(video: Path) -> dict:
    video = video.expanduser().resolve(strict=True)
    info = video.stat()
    return {"path": str(video), "size": info.st_size, "mtime_ns": info.st_mtime_ns}


def clip_run_dir(video: Path, *, runs_dir: Path, model: str, language: str) -> Path:
    info = video.stat()
    key = cache_key({"file": str(video), "size": info.st_size, "mtime_ns": info.st_mtime_ns,
                     "model": model, "language": language})
    return runs_dir / f"clip-{key[:20]}"


def _load_finished(path: Path, identity: dict[str, str], duration: float) -> Transcript | None:
    try:
        transcript = Transcript.model_validate_json(path.read_bytes())
    except (FileNotFoundError, ValidationError):
        return None
    if any(getattr(transcript, name) != value for name, value in identity.items()):
        return None
    if transcript.segments and transcript.segments[-1].end > duration:
        return None
    return transcript


def _publish_transcript(output: Path, transcript: Transcript) -> Transcript:
    # 中文的简繁转换只应用于交付文本，保留缓存和断点里的 ASR 原始输出。
    if transcript.language == "zh" and transcript.segments:
        convert = OpenCC("t2s").convert
        segments = [segment.model_copy(update={"text": convert(segment.text)}) for segment in transcript.segments]
        transcript = transcript.model_copy(update={"segments": segments})
    write_atomic(output, (transcript.model_dump_json(indent=2) + "\n").encode("utf-8"))
    return transcript


def _recognize(
    audio: Path, partial: Path, transcript: Transcript, *, renderer: FFmpeg,
    duration: float, transcribe: Transcriber, offset: float, events: RunEventLog,
) -> None:
    if offset >= duration:
        return
    source = renderer.path_in_run(renderer.run_dir / "audio.remaining.wav") if offset else audio
    try:
        if offset:
            renderer.seek_clip_audio(audio, source, start=offset)
        previous_end = offset
        with partial.open("ab") as journal:
            events.append("asr.started", {"offset": offset})
            for span in transcribe(source, model=transcript.model, language=transcript.language):
                if not math.isfinite(span.start) or not math.isfinite(span.end):
                    raise ValueError("ASR 返回了无效的时间戳")
                text = span.text.strip()
                start = max(previous_end, round(offset + span.start, 6))
                end = min(duration, round(offset + span.end, 6))
                if not text or end <= start:
                    continue
                segment = TranscriptSegment(id=len(transcript.segments), start=start, end=end, text=text)
                journal.write(segment.model_dump_json().encode("utf-8") + b"\n")
                journal.flush()
                transcript.segments.append(segment)
                previous_end = end
    finally:
        if offset:
            source.unlink(missing_ok=True)


def transcribe_run(
    video: Path, *, renderer: FFmpeg, model: str, language: str,
    transcribe: Transcriber = transcribe_local, cache_root: Path = CACHE_ROOT / "transcript",
) -> Transcript:
    def path(name: str) -> Path:
        return renderer.path_in_run(renderer.run_dir / name)

    with span("transcribe", run_dir=renderer.run_dir, model=model, language=language) as stage:
        event_path = path("events.jsonl")
        # 同一个 run 的音频、断点和事件由一个进程持有，进程退出时系统释放锁。
        with open_audit(event_path) as event_stream:
            messages = read_complete_jsonl(event_path)
            seq = json.loads(messages[-1])["seq"] + 1 if messages else 0
            events = RunEventLog(event_stream, renderer.run_dir.name, start_seq=seq)
            events.append("run.started", {"video": video.name, "model": model, "language": language})
            try:
                audio = path("audio.wav")
                renderer.extract_clip_audio(video, audio)
                with audio.open("rb") as stream:
                    audio_sha256 = hashlib.file_digest(stream, "sha256").hexdigest()
                with wave.open(str(audio), "rb") as stream:
                    duration = stream.getnframes() / stream.getframerate()
                identity = {"audio_sha256": audio_sha256, "model": model, "language": language}
                cache = cache_root / f"{cache_key(identity)}.json"
                source = source_identity(video)
                write_run_record(path("clip_source.json"), source | {"audio_sha256": audio_sha256})
                output = path("transcript.json")
                finished = _load_finished(cache, identity, duration) or _load_finished(output, identity, duration)
                if finished is not None:
                    finished = _publish_transcript(output, finished)
                    events.append("asr.cache_hit", {"segments": len(finished.segments), "audio_sha256": audio_sha256})
                    events.append("run.completed", {"segments": len(finished.segments)})
                    stage.update(cache_hit=True, segments=len(finished.segments), audio_sha256=audio_sha256)
                    return finished

                partial, binding = path("transcript.partial.jsonl"), path("transcript.input.json")
                current = json.dumps(identity, sort_keys=True).encode("utf-8")
                if not binding.exists() or binding.read_bytes() != current:
                    output.unlink(missing_ok=True)
                    partial.unlink(missing_ok=True)
                    write_atomic(binding, current)
                segments = [TranscriptSegment.model_validate_json(line) for line in read_complete_jsonl(partial)]
                transcript = Transcript(**identity, segments=segments)
                offset = segments[-1].end if segments else 0.0
                if offset > duration:
                    raise ValueError("转写断点超过音频末尾")
                if segments:
                    events.append("asr.resumed", {"offset": offset, "next_id": len(segments)})
                _recognize(audio, partial, transcript, renderer=renderer, duration=duration,
                           transcribe=transcribe, offset=offset, events=events)
                content = (transcript.model_dump_json(indent=2) + "\n").encode("utf-8")
                cache_root.mkdir(parents=True, exist_ok=True)
                write_atomic(cache, content)
                transcript = _publish_transcript(output, transcript)
                events.append("run.completed", {"segments": len(transcript.segments)})
                stage.update(cache_hit=False, segments=len(transcript.segments), audio_sha256=audio_sha256)
                return transcript
            except (Exception, KeyboardInterrupt) as exc:
                events.append("run.failed", {"error_class": type(exc).__name__})
                raise
