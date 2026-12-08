"""命令行入口：根据主题生成分镜 JSON。"""

import argparse
import json
import sys
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path

from agent.generation import StoryboardGenerationError, generate_storyboard
from runtime.llm import ModelCallError, call_model
from schemas import is_valid_target_seconds


def main() -> int:
    parser = argparse.ArgumentParser(description="根据主题生成视频分镜")
    parser.add_argument("topic", help="视频主题")
    parser.add_argument("--seconds", type=int, required=True, help="目标时长（秒）")
    args = parser.parse_args()
    if not is_valid_target_seconds(args.seconds):
        parser.error("--seconds 必须是正整数")

    # 在入口绑定真实模型，agent 的同一个生成函数也能接收测试用的假模型。
    try:
        storyboard = generate_storyboard(args.topic, args.seconds, call_model)
    except StoryboardGenerationError as exc:
        # 修复次数耗尽时保留 agent 收集的每轮输出预览和校验错误，便于回查。
        filename = "attempts.json"
        payload = json.dumps([asdict(attempt) for attempt in exc.attempts], ensure_ascii=False, indent=2)
        print(str(exc), file=sys.stderr)
        exit_code = 1
    except ModelCallError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    else:
        filename = "storyboard.json"
        payload = storyboard.model_dump_json(indent=2)
        exit_code = 0

    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    run_dir = Path("runs") / timestamp
    run_dir.mkdir(parents=True)
    output = run_dir / filename
    output.write_text(payload + "\n", encoding="utf-8")
    print(output)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
