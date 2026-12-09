"""为每镜旁白生成 MP3，并记录音频时长与分镜时长的差值。"""

import argparse
import sys
from dataclasses import asdict
from pathlib import Path

import httpx

from pipeline.artifacts import read_storyboard, write_atomic, write_shot_manifest
from schemas import Storyboard
from tools.tts import MODEL, MiniMaxTTSTool, TTSToolError

VOICE_ID = "Chinese (Mandarin)_Lyrical_Voice"


def generate_run_voice(run_dir: Path, *, storyboard: Storyboard, tool: MiniMaxTTSTool) -> bool:
    audio_dir = run_dir / "audio"
    audio_dir.mkdir(exist_ok=True)
    manifest = run_dir / "voice.json"
    records: list[dict] = []
    all_succeeded = True

    for shot in storyboard.shots:
        path = audio_dir / f"shot_{shot.shot:02d}.mp3"
        record = {
            "shot": shot.shot,
            "narration": shot.narration,
            "voice_id": VOICE_ID,
            "storyboard_seconds": shot.seconds,
        }
        try:
            result = tool.synthesize(shot.narration, voice_id=VOICE_ID)
        except TTSToolError as exc:
            all_succeeded = False
            record.update(
                status="failed", path=None, actual_seconds=None, delta_seconds=None,
                model=MODEL, trace_id=exc.trace_id, audio_length_ms=None,
                usage_characters=None, cost=None, currency=None,
                error_code=exc.code, provider_code=exc.provider_code, http_status=exc.http_status,
            )
        else:
            length_ms = result.metadata.audio_length_ms
            write_atomic(path, result.content)
            record.update(
                status="success", path=path.relative_to(run_dir).as_posix(),
                actual_seconds=length_ms / 1000,
                delta_seconds=(length_ms - shot.seconds * 1000) / 1000,
                **asdict(result.metadata),
            )

        records.append(record)
        write_shot_manifest(manifest, records)

    return all_succeeded


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path, help="包含 storyboard.json 的运行目录")
    args = parser.parse_args(argv)

    try:
        storyboard = read_storyboard(args.run_dir)
    except (OSError, ValueError) as exc:
        parser.error(f"无法读取分镜（{type(exc).__name__}）")

    with httpx.Client(timeout=httpx.Timeout(90.0, connect=10.0)) as client:
        try:
            tool = MiniMaxTTSTool.from_env(client=client)
        except TTSToolError as exc:
            print(f"MiniMax 配置失败（{exc.code}），请检查 MINIMAX_API_KEY 和 MINIMAX_BASE_URL", file=sys.stderr)
            return 2
        succeeded = generate_run_voice(args.run_dir, storyboard=storyboard, tool=tool)

    print(f"{'配音完成' if succeeded else '部分或全部镜头配音失败'}，记录见 {args.run_dir / 'voice.json'}")
    return 0 if succeeded else 1


if __name__ == "__main__":
    raise SystemExit(main())
