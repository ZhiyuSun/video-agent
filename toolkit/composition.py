"""从运行目录内的逐镜素材合成并校验 MP4。"""

import hashlib
import json
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Literal

from schemas import Storyboard
from toolkit.artifacts import read_shot_manifest, write_atomic
from tools.ffmpeg import FFmpeg, FFmpegError, FFmpegTimeout

RENDER_TIMEOUT_SECONDS = 300.0
RenderStage = Literal["shot_probe", "shot_render", "concat", "verify"]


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
    subtitles = {
        record["shot"]: record["narration"] for record in voice_records if record["status"] in {"success", "cached"}
    }
    segments = []
    records = []
    stage: RenderStage = "shot_probe"
    shot_number = None

    try:
        for shot in storyboard.shots:
            stage, shot_number = "shot_probe", shot.shot
            name = f"shot_{shot.shot:02d}"
            audio = run_dir / "audio" / f"{name}.mp3"
            info = renderer.probe(audio, deadline=deadline)
            if not info.has_audio:
                raise FFmpegError(f"{audio.name} 缺少音频流")
            duration = max(Decimal(shot.seconds), info.duration)
            stage = "shot_render"
            segment = renderer.render_segment(
                image_path=run_dir / "images" / f"{name}.png",
                audio_path=audio,
                duration=duration,
                subtitle=subtitles.get(shot.shot, shot.narration),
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
            })

        stage, shot_number = "concat", None
        expected = sum((segment.duration for segment in segments), Decimal(0))
        with TemporaryDirectory(prefix=".final-", dir=run_dir) as scratch:
            candidate = Path(scratch) / "final.mp4"
            renderer.concat(segments, output_path=candidate, deadline=deadline)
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
            _write_render_record(manifest_path, failure)
        except OSError:
            exc.add_note("无法写入 render.json")
        raise

    result = {
        "status": "success",
        "path": final_path.relative_to(run_dir).as_posix(),
        "shots": records,
        "expected_duration_seconds": float(expected),
        "actual_duration_seconds": float(actual.duration),
        "sha256": sha256,
    }
    _write_render_record(manifest_path, result)
    return result


def _write_render_record(path: Path, record: dict) -> None:
    write_atomic(path, (json.dumps(record, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
