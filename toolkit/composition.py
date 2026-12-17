"""从运行目录内的逐镜素材合成并校验 MP4。"""

import hashlib
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from schemas import Storyboard
from runtime.redaction import run_redactor
from toolkit.artifacts import read_shot_manifest, write_run_record
from tools.ffmpeg import FFmpeg, FFmpegError, FFmpegTimeout, SubtitleCue

RENDER_TIMEOUT_SECONDS = 300.0
RenderStage = Literal["shot_probe", "shot_render", "concat", "audio_master", "verify"]


def voice_sentence_cues(raw: object) -> tuple[SubtitleCue, ...]:
    if not isinstance(raw, list):
        return ()
    cues = []
    for row in raw:
        if not isinstance(row, dict):
            return ()
        text, start, end = row.get("text"), row.get("start_ms"), row.get("end_ms")
        if not isinstance(text, str) or not text.strip() or type(start) is not int or type(end) is not int:
            return ()
        cues.append(SubtitleCue(run_redactor()(text), Decimal(start) / 1000, Decimal(end) / 1000))
    return tuple(cues)


def render_run(storyboard: Storyboard, *, renderer: FFmpeg, total_timeout: float = RENDER_TIMEOUT_SECONDS) -> dict:
    started = renderer.clock()
    deadline = started + total_timeout
    run_dir = renderer.run_dir
    segment_dir = renderer.path_in_run(run_dir / "segments")
    final_path = run_dir / "final.mp4"
    renderer.path_in_run(final_path)
    manifest_path = renderer.path_in_run(run_dir / "render.json")
    manifest_path.unlink(missing_ok=True)
    final_path.unlink(missing_ok=True)
    segment_dir.mkdir(exist_ok=True)
    # 逐镜配音可能换过文案，字幕要跟实际保存的旁白一致。
    voice_records = read_shot_manifest(renderer.path_in_run(run_dir / "voice.json"))
    voices = {record["shot"]: record for record in voice_records if record["status"] in {"success", "cached"}}
    diagram_shots = {
        row["shot"] for row in read_shot_manifest(renderer.path_in_run(run_dir / "images.json"))
        if row.get("source") == "diagram"
    }
    segments = []
    records = []
    stage: RenderStage = "shot_probe"
    shot_number = None
    redact = run_redactor()

    try:
        for shot in storyboard.shots:
            stage, shot_number = "shot_probe", shot.shot
            name = f"shot_{shot.shot:02d}"
            audio = run_dir / "audio" / f"{name}.mp3"
            info = renderer.probe(audio, deadline=deadline)
            if not info.has_audio:
                raise FFmpegError(f"{audio.name} 缺少音频流")
            duration = max(Decimal(shot.seconds), info.duration)
            voice = voices.get(shot.shot, {})
            stage = "shot_render"
            segment = renderer.render_segment(
                image_path=run_dir / "images" / f"{name}.png",
                audio_path=audio,
                duration=duration,
                subtitle=redact(voice.get("narration", shot.narration)),
                audio_duration=info.duration,
                shot=shot.shot,
                diagram=shot.source == "diagram" or shot.shot in diagram_shots,
                sentence_cues=voice_sentence_cues(voice.get("subtitles")),
                output_path=segment_dir / f"{name}.mp4",
                deadline=deadline,
            )
            segments.append(segment)
            records.append({
                "shot": shot.shot,
                "path": segment.path.relative_to(run_dir).as_posix(),
                "storyboard_seconds": shot.seconds,
                "audio_seconds": float(info.duration),
                "target_seconds": float(duration),
                "render_seconds": float(segment.duration),
                "motion": segment.motion,
                "subtitle_timing": segment.subtitle_timing,
                "subtitles": [{"text": cue.text, "start_seconds": float(cue.start), "end_seconds": float(cue.end)}
                              for cue in segment.subtitles],
            })

        stage, shot_number = "concat", None
        expected = sum((segment.duration for segment in segments), Decimal(0))
        with TemporaryDirectory(prefix=".final-", dir=run_dir) as scratch:
            candidate = Path(scratch) / "final.mp4"
            joined = Path(scratch) / "joined.mp4"
            renderer.concat(segments, output_path=joined, deadline=deadline)
            stage = "audio_master"
            audio_master = renderer.master_audio(joined, output_path=candidate, duration=expected, deadline=deadline)
            stage = "verify"
            actual = renderer.verify_final(candidate, expected_duration=expected, deadline=deadline)
            with candidate.open("rb") as file:
                sha256 = hashlib.file_digest(file, "sha256").hexdigest()
            renderer.time_remaining(deadline)
            candidate.replace(final_path)
    except FFmpegError as exc:
        if isinstance(exc, FFmpegTimeout):
            error_code = "timeout"
        elif stage in {"shot_probe", "verify"}:
            error_code = "verify_failed"
        else:
            error_code = "ffmpeg_failed"
        failure = {
            "status": "failed", "error_code": error_code, "stage": stage,
            "shot": shot_number, "elapsed_seconds": renderer.clock() - started,
        }
        try:
            write_run_record(manifest_path, failure)
        except OSError:
            exc.add_note("无法写入 render.json")
        raise

    result = {
        "status": "success",
        "path": final_path.relative_to(run_dir).as_posix(),
        "shots": records,
        "expected_duration_seconds": float(expected),
        "actual_duration_seconds": float(actual.duration),
        "audio_master": audio_master,
        "sha256": sha256,
    }
    write_run_record(manifest_path, result)
    return result
