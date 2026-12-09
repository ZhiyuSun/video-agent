"""命令行入口：根据主题生成分镜 JSON。"""

import argparse
import sys
from time import perf_counter

from runtime.storyboard_run import run_storyboard
from schemas import is_valid_target_seconds


def main() -> int:
    parser = argparse.ArgumentParser(description="根据主题生成视频分镜")
    parser.add_argument("topic", help="视频主题")
    parser.add_argument("--seconds", type=int, required=True, help="目标时长（秒）")
    parser.add_argument("--thinking", choices=("enabled", "disabled"), help="显式设置 DeepSeek 思考模式")
    args = parser.parse_args()
    if not is_valid_target_seconds(args.seconds):
        parser.error("--seconds 必须是正整数")

    result = run_storyboard(args.topic, args.seconds, thinking=args.thinking, clock=perf_counter)
    if result.error_message is not None:
        print(result.error_message, file=sys.stderr)
    print(result.run_dir / ("storyboard.json" if result.status == "success" else "attempts.json"))
    return 0 if result.status == "success" else 1


if __name__ == "__main__":
    raise SystemExit(main())
