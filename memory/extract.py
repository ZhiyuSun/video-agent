"""从单次切片反馈提炼待审核的类型化偏好。"""

import json
from html import escape
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined
from pydantic import ValidationError

from agent.validated_generation import generate_validated
from agent.validation import _unwrap_json_fence
from llm_types import Message, ModelCall

from .preferences import PreferenceValue, StrictModel

PROMPT_VERSION = "v1"


class Proposal(StrictModel):
    preference: PreferenceValue | None


def propose_preference(feedback: str, call_model: ModelCall) -> PreferenceValue | None:
    root = Path(__file__).resolve().parents[1] / "prompts" / "channel_memory"
    env = Environment(loader=FileSystemLoader(root), undefined=StrictUndefined)
    template = env.get_template(f"{PROMPT_VERSION}.j2").module
    messages: list[Message] = [
        {"role": "system", "content": template.system(json.dumps(Proposal.model_json_schema(), ensure_ascii=False))},
        {"role": "user", "content": template.user(escape(feedback, quote=False))},
    ]

    def validate(raw: str):
        try:
            return Proposal.model_validate_json(_unwrap_json_fence(raw)), []
        except ValidationError as exc:
            return None, [
                {"path": ".".join(map(str, item["loc"])) or "$", "code": item["type"], "message": item["msg"]}
                for item in exc.errors(include_input=False, include_url=False, include_context=False)
            ]

    def repair(issues):
        errors = "\n".join(f"- {item['path']} ({item['code']})：{item['message']}" for item in issues)
        return f"按原反馈修复以下错误，重新返回完整的偏好 JSON。\n{errors}"

    result, _ = generate_validated(messages, call_model, validate, repair, output_name="偏好")
    return result.preference
