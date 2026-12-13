"""只给模型看召回窗口，让它选取一段与主题直接相关的完整内容。"""

from collections.abc import Callable, Sequence
from html import escape
from pathlib import Path

from jinja2 import Environment, FileSystemLoader, StrictUndefined
from pydantic import Field

from agent.clip_review import TimedSentence
from agent.highlights import Candidate, Candidates, Highlight, build_repair, schema_json, validate_candidates
from agent.validated_generation import RoundResult, generate_validated, ignore_round
from llm_types import Message, ModelCall
from memory.preferences import ChannelPreferences, NO_PREFERENCES

PROMPT_VERSION = "v2"


class QueryCandidates(Candidates):
    candidates: list[Candidate] = Field(max_length=1)


def select_clip(
    query: str, segments: Sequence[TimedSentence], windows: list[tuple[int, int]], call_model: ModelCall,
    *, on_round_end: Callable[[int, RoundResult], None] = ignore_round,
    preferences: ChannelPreferences = NO_PREFERENCES,
) -> Highlight | None:
    if not windows:
        return None
    root = Path(__file__).resolve().parents[1] / "prompts" / "clip_query"
    environment = Environment(loader=FileSystemLoader(root), undefined=StrictUndefined)
    template = environment.get_template(f"{PROMPT_VERSION}.j2").module
    rows = [
        "\n".join(f"[{item.id}] {item.start:.3f}–{item.end:.3f}s {escape(' '.join(item.text.split()), quote=False)}"
                  for item in segments[first:last + 1])
        for first, last in windows
    ]
    timestamps = {item.id: (item.start, item.end)
                  for first, last in windows for item in segments[first:last + 1]}
    bounds = preferences.duration
    messages: list[Message] = [
        {"role": "system", "content": template.system(schema_json(QueryCandidates), bounds.min_seconds,
                                                      bounds.max_seconds, preferences.title_chars)},
        {"role": "user", "content": template.user(escape(query, quote=False), rows, preferences.prompt_data())},
    ]

    def validate(raw: str):
        results, issues = validate_candidates(raw, chunk=1, timestamps=timestamps,
                                              schema=QueryCandidates, preferences=preferences)
        if issues or not results:
            return results, issues
        item = results[0]
        for index, (first, last) in enumerate(windows, start=1):
            if first <= item.start_segment_id <= item.end_segment_id <= last:
                return [item.model_copy(update={"chunk": index})], []
        return None, [{"path": "candidates.0", "code": "cross_window",
                       "message": "起止句必须在同一个窗口内，不能跨越未提供的字幕"}]

    results, _ = generate_validated(
        messages, call_model, validate, build_repair, output_name="定向片段", on_round_end=on_round_end,
    )
    return results[0] if results else None
