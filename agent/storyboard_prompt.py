"""渲染首轮分镜消息并计算可追溯的指纹。"""

import json
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Literal

from jinja2 import Environment, FileSystemLoader, StrictUndefined

import schemas
from llm_types import Message


_TEMPLATE_DIR = Path(__file__).resolve().parents[1] / "prompts" / "storyboard"
_LOOKUP_SECONDS = 30
_ENVIRONMENT = Environment(
    loader=FileSystemLoader(_TEMPLATE_DIR),
    undefined=StrictUndefined,
    trim_blocks=True,
    lstrip_blocks=True,
)


@dataclass(frozen=True)
class RenderedStoryboardPrompt:
    system: Message
    user: Message
    version: str
    fingerprint: str


def render_storyboard_prompt(
    topic: str, target_seconds: int, *, version: Literal["v1", "v2", "v3", "animation-v1"] = "v3",
) -> RenderedStoryboardPrompt:
    """用版本化模板生成系统消息、用户消息及其 SHA-256 指纹。"""
    if not schemas.is_valid_target_seconds(target_seconds):
        raise TypeError("target_seconds 必须是正整数")

    # 整段秒数取速率分母的倍数，长镜头按整段加余数查表时不会重复向下取整。
    _, denominator = schemas.MAX_NARRATION_RATE.as_integer_ratio()
    block_seconds = max(1, _LOOKUP_SECONDS // denominator) * denominator
    template = _ENVIRONMENT.get_template(f"{version}.j2")
    schema = schemas.Storyboard.model_json_schema()
    if version in ("v1", "v2"):
        del schema["properties"]["cast"]
        del schema["$defs"]["Shot"]["properties"]["characters"]
        del schema["$defs"]["Character"]
    rendered = template.make_module({
        "topic": topic,
        "max_diagram_shots": schemas.MAX_DIAGRAM_SHOTS,
        "max_animation_lines": schemas.MAX_ANIMATION_LINES,
        "target_seconds": target_seconds,
        "total_max_chars": schemas.max_narration_chars(target_seconds),
        "block_seconds": block_seconds,
        "block_max_chars": schemas.max_narration_chars(block_seconds),
        "shot_budgets": {
            seconds: schemas.max_narration_chars(seconds)
            for seconds in range(1, min(target_seconds, block_seconds) + 1)
        },
        "schema_json": json.dumps(schema, ensure_ascii=False),
    })
    system: Message = {"role": "system", "content": rendered.system().strip()}
    user: Message = {"role": "user", "content": rendered.user().strip()}
    messages_json = json.dumps([system, user], ensure_ascii=False, separators=(",", ":"))
    fingerprint = sha256(messages_json.encode("utf-8")).hexdigest()
    return RenderedStoryboardPrompt(system, user, version, fingerprint)
