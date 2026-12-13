"""把本地视频转写为带时间戳的字幕。"""

import argparse
import sys
from pathlib import Path

from pipeline.transcript import clip_run_dir, transcribe_run
from tools.ffmpeg import FFmpeg, FFmpegError, resolve_run_path


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("video", type=Path, help="本地带音轨的视频文件")
    parser.add_argument("--model", default="base", help="faster-whisper 模型名，默认 base")
    parser.add_argument("--language", default="zh", help="识别语言，默认 zh")
    args = parser.parse_args(argv)
    model, language = args.model.strip(), args.language.strip()
    if not model or not language:
        parser.error("模型和识别语言不能为空")

    try:
        video = args.video.expanduser().resolve(strict=True)
        if not video.is_file():
            raise ValueError("视频必须是本地普通文件")
        runs_dir = (Path(__file__).resolve().parent / "runs").resolve()
        runs_dir.mkdir(exist_ok=True)
        run_dir = resolve_run_path(runs_dir, clip_run_dir(video, runs_dir=runs_dir, model=model, language=language))
        run_dir.mkdir(exist_ok=True)
        print(f"转写目录 {run_dir}", flush=True)
        transcript = transcribe_run(video, renderer=FFmpeg(run_dir), model=model, language=language)
    except KeyboardInterrupt:
        print("转写已中断。重跑同一命令可继续。", file=sys.stderr)
        return 130
    except (OSError, ValueError, RuntimeError, FFmpegError) as exc:
        print(f"转写失败：{exc}", file=sys.stderr)
        return 1
    print(f"共 {len(transcript.segments)} 条字幕，见 {run_dir / 'transcript.json'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
