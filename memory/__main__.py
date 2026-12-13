"""写入、提炼和审批频道偏好。"""

import argparse
import json
from pathlib import Path

from llm_types import ModelCallError
from runtime.gateway import ModelGateway
from runtime.redaction import run_redactor

from .extract import propose_preference
from .preferences import PREFERENCE
from .store import ChannelMemory, RunFeedback


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--channel", required=True)
    commands = parser.add_subparsers(dest="command", required=True)
    direct = commands.add_parser("set", help="直接写入已批准的偏好")
    direct.add_argument("key", choices=("title_style", "max_title_chars", "duration", "banned_words"))
    direct.add_argument("value", help="title_style 为直接文本，其余类型用 JSON")
    feedback = commands.add_parser("propose", help="从一次 run 的反馈提炼待审批偏好")
    feedback.add_argument("run_dir", type=Path)
    feedback.add_argument("feedback")
    approval = commands.add_parser("approve", help="批准本频道的一条偏好")
    approval.add_argument("id")
    commands.add_parser("show", help="查看当前生效的偏好")
    args = parser.parse_args(argv)

    try:
        memory = ChannelMemory(args.channel)
        if args.command == "set":
            value = args.value if args.key == "title_style" else json.loads(args.value)
            preference = PREFERENCE.validate_python({"key": args.key, "value": value})
            print(f"已批准 {memory.add(preference)}")
        elif args.command == "propose":
            run = args.run_dir.expanduser().resolve(strict=True)
            if not (run / "transcript.json").is_file():
                raise ValueError("run 目录缺少 transcript.json")
            redact = run_redactor()
            source = RunFeedback(run_id=redact(run.name), feedback=redact(args.feedback.strip()))
            gateway = ModelGateway("channel_memory", thinking="disabled")
            preference = propose_preference(source.feedback, gateway)
            if preference is None:
                print("反馈没有可提炼的频道偏好")
            else:
                print(f"待审批 {memory.add(preference, source=source, model=gateway.last_transport.served_model)}")
        elif args.command == "approve":
            memory.approve(args.id)
            print(f"已批准 {args.id}")
        else:
            print(memory.snapshot().model_dump_json(indent=2))
    except (OSError, ValueError, RuntimeError, ModelCallError) as exc:
        parser.exit(1, f"频道偏好操作失败：{run_redactor()(str(exc))}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
