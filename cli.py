"""命令行入口：根据主题生成分镜 JSON。"""

import argparse
import json
import sys
from collections.abc import Callable
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter

from agent.generation import (
    StoryboardGenerationError,
    StoryboardModelCallError,
    generate_storyboard_with_attempts,
)
from llm_types import Message, ModelCallErrorCode
from runtime.llm import OpenAIChatModel
from runtime.retry import TransportAttempts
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
    parser.add_argument("--thinking", choices=("enabled", "disabled"), help="显式设置 DeepSeek 思考模式")
    args = parser.parse_args()
    if not is_valid_target_seconds(args.seconds):
        parser.error("--seconds 必须是正整数")

    started_at = datetime.now(timezone.utc)
    started = perf_counter()
    model = OpenAIChatModel(thinking=args.thinking)
    round_durations: list[float] = []
    round_transport: list[TransportAttempts] = []

    def timed_call(messages: list[Message]) -> str:
        round_started = perf_counter()
        try:
            return model(messages)
        finally:
            # 失败的模型调用也占一轮，并记录其耗时。
            round_durations.append(perf_counter() - round_started)
            round_transport.append(model.last_transport)

    error_type: ModelCallErrorCode | None = None
    last_round_error_codes = None
    storyboard = None
    try:
        result = generate_storyboard_with_attempts(args.topic, args.seconds, timed_call)
    except (StoryboardGenerationError, StoryboardModelCallError) as exc:
        if isinstance(exc, StoryboardModelCallError):
            status = "model_call_failed"
            error_type = exc.code
        else:
            status = "repair_exhausted"
            last_round_error_codes = exc.attempts[-1].error_codes
        attempts = exc.attempts
        prompt = exc.prompt
        print(model.redact(str(exc)), file=sys.stderr)
        exit_code = 1
    else:
        status = "success"
        storyboard = result.storyboard
        attempts = result.attempts
        prompt = result.prompt
        exit_code = 0

    run = {
        "status": status,
        "topic": args.topic,
        "target_seconds": args.seconds,
        "prompt_version": prompt.version,
        "prompt_fingerprint": prompt.fingerprint,
        "model": model.model,
        "request_parameters": model.request_parameters,
        "started_at": started_at.isoformat(),
        "duration_seconds": perf_counter() - started,
        "round_count": len(round_durations),
        "round_durations_seconds": round_durations,
        "round_transport": [asdict(transport) for transport in round_transport],
    }
    if error_type is not None:
        run["error_type"] = error_type
    if last_round_error_codes is not None:
        run["last_round_error_codes"] = last_round_error_codes

    timestamp = started_at.strftime("%Y%m%dT%H%M%S.%fZ")
    run_dir = Path("runs") / timestamp
    run_dir.mkdir(parents=True)
    artifacts: dict[str, object] = {"attempts.json": [asdict(attempt) for attempt in attempts]}
    if storyboard is not None:
        artifacts["storyboard.json"] = storyboard.model_dump(mode="json")
    artifacts["run.json"] = run
    for name, data in artifacts.items():
        safe_data = _redact_text_values(data, model.redact)
        content = json.dumps(safe_data, ensure_ascii=False, indent=2)
        (run_dir / name).write_text(content + "\n", encoding="utf-8")
    print(run_dir / ("storyboard.json" if storyboard is not None else "attempts.json"))
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
