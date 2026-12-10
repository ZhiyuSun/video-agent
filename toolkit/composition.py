"""从运行目录内的逐镜素材合成并校验 MP4。"""

import hashlib
import json
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from toolkit.artifacts import read_shot_manifest, write_atomic
from schemas import Storyboard
from tools.ffmpeg import FFmpeg, FFmpegError


def render_run(storyboard: Storyboard, *, renderer: FFmpeg) -> dict:
    run_dir = renderer.run_dir
    segment_dir = renderer.path_in_run(run_dir / "segments")
    final_path = renderer.path_in_run(run_dir / "final.mp4")
    manifest_path = renderer.path_in_run(run_dir / "render.json")
    manifest_path.unlink(missing_ok=True)
    segment_dir.mkdir(exist_ok=True)
    # 逐镜配音可能换过文案，字幕要跟实际保存的旁白一致。
    voice_records = read_shot_manifest(renderer.path_in_run(run_dir / "voice.json"))
    subtitles = {
        record["shot"]: record["narration"] for record in voice_records if record["status"] in {"success", "cached"}
    }
    segments = []
    records = []

    for shot in storyboard.shots:
        name = f"shot_{shot.shot:02d}"
        audio = run_dir / "audio" / f"{name}.mp3"
        info = renderer.probe(audio)
        if not info.has_audio:
            raise FFmpegError(f"{audio.name} 缺少音频流")
        duration = max(Decimal(shot.seconds), info.duration)
        segment = renderer.render_segment(
            image_path=run_dir / "images" / f"{name}.png",
            audio_path=audio,
            duration=duration,
            subtitle=subtitles.get(shot.shot, shot.narration),
            output_path=segment_dir / f"{name}.mp4",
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

    expected = sum((segment.duration for segment in segments), Decimal(0))
    with TemporaryDirectory(prefix=".final-", dir=run_dir) as scratch:
        candidate = Path(scratch) / "final.mp4"
        renderer.concat(segments, output_path=candidate)
        actual = renderer.verify_final(candidate, expected_duration=expected)
        with candidate.open("rb") as file:
            sha256 = hashlib.file_digest(file, "sha256").hexdigest()
        candidate.replace(final_path)

    result = {
        "status": "success",
        "path": final_path.relative_to(run_dir).as_posix(),
        "shots": records,
        "expected_duration_seconds": float(expected),
        "actual_duration_seconds": float(actual.duration),
        "sha256": sha256,
    }
    write_atomic(manifest_path, (json.dumps(result, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
    return result
