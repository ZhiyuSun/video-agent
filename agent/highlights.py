"""定义高光候选协议和基于字幕时间轴的校验。"""

import json
from collections import Counter
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from memory.preferences import ChannelPreferences, MAX_TITLE_CHARS, NO_PREFERENCES

from .validation import ValidationIssue, _unwrap_json_fence

PROMPT_VERSION = "v4"


class Candidate(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", str_strip_whitespace=True)

    start_segment_id: int
    end_segment_id: int
    title: str = Field(min_length=1, max_length=MAX_TITLE_CHARS)
    reason: str = Field(min_length=1, max_length=250)
    score: int = Field(ge=1, le=5)


class Candidates(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    candidates: list[Candidate] = Field(max_length=3)


class Highlight(Candidate):
    chunk: int
    start: float
    end: float
    duration: float


def load_prompt():
    root = Path(__file__).resolve().parents[1] / "prompts" / "highlights"
    environment = Environment(loader=FileSystemLoader(root), undefined=StrictUndefined)
    return environment.get_template(f"{PROMPT_VERSION}.j2").module


def schema_json(schema: type[Candidates] = Candidates) -> str:
    return json.dumps(schema.model_json_schema(), ensure_ascii=False, separators=(",", ":"))


def validate_candidates(
    raw: str, *,
    chunk: int,
    timestamps: dict[int, tuple[float, float]],
    schema: type[Candidates] = Candidates,
    preferences: ChannelPreferences = NO_PREFERENCES,
) -> tuple[list[Highlight] | None, list[ValidationIssue]]:
    try:
        result = schema.model_validate_json(_unwrap_json_fence(raw))
    except ValidationError as exc:
        return None, [
            {"path": ".".join(map(str, item["loc"])) or "$", "code": item["type"], "message": item["msg"]}
            for item in exc.errors(include_input=False, include_url=False, include_context=False)
        ]

    issues: list[ValidationIssue] = []
    highlights: list[Highlight] = []
    for index, candidate in enumerate(result.candidates):
        first, last = candidate.start_segment_id, candidate.end_segment_id
        path = f"candidates.{index}"
        outside = False
        for field, segment_id in (("start_segment_id", first), ("end_segment_id", last)):
            if segment_id not in timestamps:
                issues.append({"path": f"{path}.{field}", "code": "segment_out_of_chunk",
                               "message": f"ID {segment_id} 不在本块 {min(timestamps)}–{max(timestamps)} 内"})
                outside = True
        if outside:
            continue
        if first > last:
            issues.append({"path": path, "code": "invalid_segment_order", "message": "开始 ID 不能大于结束 ID"})
            continue
        start, end = timestamps[first][0], timestamps[last][1]
        duration = round(end - start, 6)
        duration_error = preferences.duration_error(duration)
        title_errors = preferences.title_errors(candidate.title)
        if duration_error:
            issues.append({"path": path, "code": "invalid_duration", "message": duration_error})
        for code, message in title_errors:
            issues.append({"path": f"{path}.title", "code": code, "message": message})
        if duration_error or title_errors:
            continue
        highlights.append(Highlight(**candidate.model_dump(), chunk=chunk, start=start, end=end, duration=duration))
    return (None, issues) if issues else (highlights, [])


def build_repair(issues: list[ValidationIssue]) -> str:
    errors = "\n".join(f"- {item['path']} ({item['code']}): {item['message']}" for item in issues)
    return f"上一个 JSON 没有通过校验。根据以下错误重新选取本块候选，并返回完整 JSON。\n{errors}"


def merge_candidates(candidates: list[Highlight], limit: int) -> list[Highlight]:
    selected: list[Highlight] = []
    chunk_counts: Counter[int] = Counter()
    remaining = candidates

    def priority(item: Highlight) -> tuple[int, int, float, float, float, int]:
        # 同分、同样入选次数时优先补较远的位置，避免名额少于块数时总是漏掉尾部。
        distance = min((abs(item.start - other.start) for other in selected), default=0.0)
        return -item.score, chunk_counts[item.chunk], -distance, item.start, item.end, item.chunk

    while remaining and len(selected) < limit:
        item = min(remaining, key=priority)
        selected.append(item)
        chunk_counts[item.chunk] += 1
        remaining = [other for other in remaining if other.end <= item.start or other.start >= item.end]
    return sorted(selected, key=lambda item: (item.start, item.end))
