"""命令行入口：根据主题生成分镜 JSON。"""

import argparse
import json
import sys
from collections.abc import Callable
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter

from agent.generation import StoryboardGenerationError, StoryboardModelCallError, generate_storyboard
from llm_types import Message
from runtime.llm import OpenAIChatModel
from schemas import is_valid_target_seconds


def _redact_text_values(value: object, redact: Callable[[str], str]) -> object:
    # 在编码 JSON 前处理文本字段，连模型原始输出的预览也不会回显密钥。
    if isinstance(value, str):
        return redact(value)
    if isinstance(value, dict):
        return {key: _redact_text_values(item, redact) for key, item in value.items()}
    if isinstance(value, list):
        return [_redact_text_values(item, redact) for item in value]
    return value


def main() -> int:
    parser = argparse.ArgumentParser(description="根据主题生成视频分镜")
    parser.add_argument("topic", help="视频主题")
    parser.add_argument("--seconds", type=int, required=True, help="目标时长（秒）")
    args = parser.parse_args()
    if not is_valid_target_seconds(args.seconds):
        parser.error("--seconds 必须是正整数")

    started_at = datetime.now(timezone.utc)
    started = perf_counter()
    model = OpenAIChatModel()
    round_durations: list[float] = []

    def timed_call(messages: list[Message]) -> str:
        round_started = perf_counter()
        try:
            return model(messages)
        finally:
            # 失败的模型调用也占一轮，并记录其耗时。
            round_durations.append(perf_counter() - round_started)

    error_type = None
    try:
        storyboard = generate_storyboard(args.topic, args.seconds, timed_call)
    except (StoryboardGenerationError, StoryboardModelCallError) as exc:
        if isinstance(exc, StoryboardModelCallError):
            status = "model_call_failed"
            error_type = type(exc.model_error).__name__
        else:
            status = "repair_exhausted"
            error_type = type(exc).__name__
        filename = "attempts.json"
        payload = [asdict(attempt) for attempt in exc.attempts]
        print(model.redact(str(exc)), file=sys.stderr)
        exit_code = 1
    else:
        status = "success"
        filename = "storyboard.json"
        payload = storyboard.model_dump(mode="json")
        exit_code = 0

    run = {
        "status": status,
        "topic": args.topic,
        "target_seconds": args.seconds,
        "model": model.model,
        "started_at": started_at.isoformat(),
        "duration_seconds": perf_counter() - started,
        "round_count": len(round_durations),
        "round_durations_seconds": round_durations,
    }
    if error_type is not None:
        run["error_type"] = error_type

    timestamp = started_at.strftime("%Y%m%dT%H%M%S.%fZ")
    run_dir = Path("runs") / timestamp
    run_dir.mkdir(parents=True)
    for name, data in ((filename, payload), ("run.json", run)):
        safe_data = _redact_text_values(data, model.redact)
        content = json.dumps(safe_data, ensure_ascii=False, indent=2)
        (run_dir / name).write_text(content + "\n", encoding="utf-8")
    print(run_dir / filename)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
