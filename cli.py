"""命令行入口：根据主题生成分镜 JSON。"""

import argparse
import sys
from math import isfinite
from time import monotonic

from runtime.storyboard_run import DEFAULT_MAX_SECONDS, run_storyboard
from schemas import is_valid_target_seconds


def main() -> int:
    parser = argparse.ArgumentParser(description="根据主题生成视频分镜")
    parser.add_argument("topic", help="视频主题")
    parser.add_argument("--seconds", type=int, required=True, help="目标时长（秒）")
    parser.add_argument("--max-seconds", type=float, default=DEFAULT_MAX_SECONDS, help="分镜生成总时限（秒，默认 180）")
    parser.add_argument("--thinking", choices=("enabled", "disabled"), help="显式设置 DeepSeek 思考模式")
    args = parser.parse_args()
    if not is_valid_target_seconds(args.seconds):
        parser.error("--seconds 必须是正整数")
    if not isfinite(args.max_seconds) or args.max_seconds <= 0:
        parser.error("--max-seconds 必须是有限的正数")

    result = run_storyboard(args.topic, args.seconds, thinking=args.thinking, max_seconds=args.max_seconds, clock=monotonic)
    if result.error_message is not None:
        print(result.error_message, file=sys.stderr)
    print(result.run_dir / ("storyboard.json" if result.status == "success" else "attempts.json"))
    return 0 if result.status == "success" else 1


if __name__ == "__main__":
    raise SystemExit(main())
