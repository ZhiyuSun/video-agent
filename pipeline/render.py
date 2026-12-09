"""使用已有的分镜图片和音频渲染成片。"""

import argparse
import hashlib
import json
import sys
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory

from pipeline.artifacts import read_storyboard, write_atomic
from schemas import Storyboard
from tools.ffmpeg import FFmpeg, FFmpegError


def render_run(storyboard: Storyboard, *, renderer: FFmpeg) -> dict:
    run_dir = renderer.run_dir
    segment_dir = renderer.path_in_run(run_dir / "segments")
    final_path = renderer.path_in_run(run_dir / "final.mp4")
    manifest_path = renderer.path_in_run(run_dir / "render.json")
    manifest_path.unlink(missing_ok=True)
    segment_dir.mkdir(exist_ok=True)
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
            subtitle=shot.narration,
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path, help="包含 storyboard.json、images 和 audio 的运行目录")
    parser.add_argument("--font", type=Path, help="用于烧录字幕的 CJK 字体文件")
    args = parser.parse_args(argv)

    try:
        storyboard = read_storyboard(args.run_dir)
        renderer = FFmpeg(args.run_dir, font_path=args.font)
        renderer.check_requirements()
        result = render_run(storyboard, renderer=renderer)
    except (FFmpegError, OSError, ValueError) as exc:
        print(f"合成失败：{exc}", file=sys.stderr)
        return 1
    print(f"合成完成，成片 {result['actual_duration_seconds']:.3f} 秒，记录见 {args.run_dir / 'render.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
