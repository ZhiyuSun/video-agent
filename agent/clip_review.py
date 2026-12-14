"""用两轮预算审查短片切点，保留被替换的切点。"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from html import escape
from pathlib import Path
from typing import Annotated, Literal, Protocol

from jinja2 import Environment, FileSystemLoader, StrictUndefined
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter, ValidationError

from llm_types import Message, ModelCall
from memory.preferences import ChannelPreferences, NO_PREFERENCES

from .highlights import Highlight
from .validation import _unwrap_json_fence

PROMPT_VERSION = "v4"
MAX_ROUNDS = 2
CONTEXT_SENTENCES = 10


class TimedSentence(Protocol):
    id: int
    start: float
    end: float
    text: str


class Check(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    ok: bool
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]


class Checks(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    has_substance: Check
    starts_at_topic_start: Check
    ends_at_topic_end: Check


class Decision(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    checks: Checks
    reason: str | None = Field(default=None, max_length=250)


class Accept(Decision):
    verdict: Literal["ok"]


class Adjust(Decision):
    verdict: Literal["adjust"]
    start_segment_id: int
    end_segment_id: int


class Drop(Decision):
    verdict: Literal["drop"]


_DECISION = TypeAdapter(Annotated[Accept | Adjust | Drop, Field(discriminator="verdict")])


@dataclass(frozen=True)
class Cut:
    start_segment_id: int
    end_segment_id: int
    start: float
    end: float

    @property
    def duration(self) -> float:
        return round(self.end - self.start, 6)


@dataclass
class ClipReview:
    original: Cut
    approved: Cut | None = None
    superseded: list[Cut] = field(default_factory=list)
    rounds: list[dict] = field(default_factory=list)
    stop_reason: str = "max_rounds"
    fallback_round: int | None = None
    error: str | None = None


def cut_from_ids(
    segments: Sequence[TimedSentence], first: int, last: int, *, lower: int, upper: int,
    preferences: ChannelPreferences = NO_PREFERENCES,
) -> Cut:
    if not lower <= first <= last <= upper:
        raise ValueError(f"起止 ID 必须按顺序落在 {lower}–{upper} 内，收到 {first}–{last}")
    cut = Cut(first, last, segments[first].start, segments[last].end)
    if error := preferences.duration_error(cut.duration):
        raise ValueError(error)
    return cut


def _rows(segments: Sequence[TimedSentence]) -> str:
    # 给出真实边界，让模型能为调整后的时长做估算。
    return "\n".join(f"[{s.id}] {s.start:.3f}–{s.end:.3f}s {escape(' '.join(s.text.split()), quote=False)}"
                     for s in segments)


def review_candidate(
    candidate: Highlight, segments: Sequence[TimedSentence], call_model: ModelCall,
    *, preferences: ChannelPreferences = NO_PREFERENCES,
) -> ClipReview:
    root = Path(__file__).resolve().parents[1] / "prompts" / "clip_review"
    env = Environment(loader=FileSystemLoader(root), undefined=StrictUndefined)
    template = env.get_template(f"{PROMPT_VERSION}.j2").module
    original = cut_from_ids(segments, candidate.start_segment_id, candidate.end_segment_id,
                            lower=0, upper=len(segments) - 1)
    lower = max(0, original.start_segment_id - CONTEXT_SENTENCES)
    upper = min(len(segments) - 1, original.end_segment_id + CONTEXT_SENTENCES)
    review = ClipReview(original)
    if errors := preferences.title_errors(candidate.title):
        review.stop_reason = "invalid_title"
        review.error = "；".join(message for _, message in errors)
        return review
    cut = original
    seen = {cut}
    fallback: tuple[Cut, int] | None = None
    feedback = preferences.duration_error(cut.duration) or ""
    bounds = preferences.duration
    preference_data = preferences.prompt_data()

    for number in range(1, MAX_ROUNDS + 1):
        first, last = cut.start_segment_id, cut.end_segment_id
        before = max(lower, first - CONTEXT_SENTENCES)
        after = min(upper, last + CONTEXT_SENTENCES)
        messages: list[Message] = [
            {"role": "system", "content": template.system(bounds.min_seconds, bounds.max_seconds)},
            {"role": "user", "content": template.user(_rows(segments[before:first]), _rows(segments[first:last + 1]),
                                                        _rows(segments[last + 1:after + 1]), feedback,
                                                        preference_data)},
        ]
        raw = call_model(messages)
        record = {"round": number, "cut": {"start_segment_id": first, "end_segment_id": last}}
        review.rounds.append(record)
        try:
            decision = _DECISION.validate_json(_unwrap_json_fence(raw))
        except ValidationError as exc:
            details = exc.errors(include_input=False, include_context=False, include_url=False)
            feedback = "决策 JSON 校验失败。 " + "；".join(
                f"{'.'.join(map(str, item['loc'])) or '$'} {item['type']}" for item in details[:4]
            )
            record.update(status="invalid", error=feedback)
            continue

        record["decision"] = decision.model_dump()
        checks = decision.checks
        if not checks.has_substance.ok:
            fallback = None
            if isinstance(decision, Drop):
                record["status"] = "dropped"
                review.stop_reason = "drop"
                return review
            feedback = "判决与 checks 不一致。has_substance 为 false 时，判决必须是 drop。请重新检查并返回完整 JSON。"
            record.update(status="invalid", error_code="decision_check_conflict", error=feedback)
            continue

        duration_error = preferences.duration_error(cut.duration)
        if duration_error is None:
            fallback = (cut, number)
        if isinstance(decision, Accept):
            if duration_error:
                feedback = f"{duration_error}。请调整切点或放弃候选。"
                record.update(status="invalid", error=feedback)
                continue
            failed = [
                name for name in ("starts_at_topic_start", "ends_at_topic_end")
                if not getattr(checks, name).ok
            ]
            if failed:
                feedback = f"{'、'.join(failed)} 为 false。如有更好的合法切点，请提出调整。"
                record.update(status="boundary_warning", warning=feedback)
                continue
            record["status"] = "approved"
            review.approved, review.stop_reason = cut, "ok"
            break
        if isinstance(decision, Drop):
            feedback = "当前片段有实质内容。请优先调整首尾，找不到更好的切点时保留当前片段。"
            record.update(status="boundary_warning", warning=feedback)
            continue

        try:
            proposed = cut_from_ids(segments, decision.start_segment_id, decision.end_segment_id,
                                    lower=before, upper=after, preferences=preferences)
        except ValueError as exc:
            feedback = f"调整无效：{exc}。请重新给出合法决策。"
            record.update(status="invalid", error=feedback)
            continue
        if proposed in seen:
            feedback = "这些切点已经审过，请选择不同切点，或给出 ok / drop。"
            record.update(status="invalid", error=feedback)
            continue
        if number == MAX_ROUNDS:
            record["status"] = "unconfirmed"
            break
        review.superseded.append(cut)
        record["status"] = "superseded"
        cut = proposed
        seen.add(cut)
        feedback = "当前片内字幕已按上轮决定更新。请逐项重新检查当前片段，再给判决。"

    if review.approved is None and fallback is not None:
        review.approved, review.fallback_round = fallback
        review.stop_reason = "boundary_fallback"
        if review.approved in review.superseded:
            review.superseded.remove(review.approved)
    return review
