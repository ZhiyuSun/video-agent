"""频道偏好的类型、快照和剪辑约束。"""

import json
from html import escape
from typing import Annotated, Literal
from unicodedata import normalize

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, TypeAdapter, model_validator

MIN_DURATION = 15
MAX_DURATION = 90
MAX_TITLE_CHARS = 28


class StrictModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class TitleStyle(StrictModel):
    key: Literal["title_style"]
    value: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=100)]


class MaxTitleChars(StrictModel):
    key: Literal["max_title_chars"]
    value: int = Field(ge=1, le=MAX_TITLE_CHARS)


class DurationRange(StrictModel):
    min_seconds: int = Field(default=MIN_DURATION, ge=MIN_DURATION, le=MAX_DURATION)
    max_seconds: int = Field(default=MAX_DURATION, ge=MIN_DURATION, le=MAX_DURATION)

    @model_validator(mode="after")
    def check_order(self) -> "DurationRange":
        if self.min_seconds > self.max_seconds:
            raise ValueError("最短时长不能超过最长时长")
        return self


class Duration(StrictModel):
    key: Literal["duration"]
    value: DurationRange


Term = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=24)]


class BannedWords(StrictModel):
    key: Literal["banned_words"]
    value: list[Term] = Field(max_length=20)


PreferenceValue = Annotated[TitleStyle | MaxTitleChars | Duration | BannedWords, Field(discriminator="key")]
PREFERENCE = TypeAdapter(PreferenceValue)
CHANNEL_NAME = r"^[\w-]{1,64}$"
ENTRY_ID = r"^[a-f0-9]{32}$"


class AppliedPreference(StrictModel):
    id: str = Field(pattern=ENTRY_ID)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    preference: PreferenceValue


class ChannelPreferences(StrictModel):
    channel: str | None = Field(default=None, pattern=CHANNEL_NAME)
    applied: tuple[AppliedPreference, ...] = ()

    @model_validator(mode="after")
    def check_unique(self) -> "ChannelPreferences":
        keys = {item.preference.key for item in self.applied}
        if len(keys) != len(self.applied) or (self.applied and self.channel is None):
            raise ValueError("频道偏好快照必须有频道名，且每个 key 至多出现一次")
        return self

    def _get(self, key: str) -> PreferenceValue | None:
        return next((item.preference for item in self.applied if item.preference.key == key), None)

    @property
    def duration(self) -> DurationRange:
        entry = self._get("duration")
        return entry.value if isinstance(entry, Duration) else DurationRange()

    @property
    def title_chars(self) -> int:
        entry = self._get("max_title_chars")
        return entry.value if isinstance(entry, MaxTitleChars) else MAX_TITLE_CHARS

    def title_errors(self, title: str) -> list[tuple[str, str]]:
        errors = []
        if len(title) > self.title_chars:
            errors.append(("title_too_long", f"标题有 {len(title)} 字，最多 {self.title_chars} 字"))
        entry = self._get("banned_words")
        if isinstance(entry, BannedWords):
            normalized = normalize("NFKC", title).casefold()
            if any(normalize("NFKC", term).casefold() in normalized for term in entry.value):
                errors.append(("banned_title_word", "标题含频道禁用词，请按频道配置换一个说法"))
        return errors

    def duration_error(self, seconds: float) -> str | None:
        bounds = self.duration
        if not bounds.min_seconds <= seconds <= bounds.max_seconds:
            return f"该段实测 {seconds:g} 秒，必须为 {bounds.min_seconds}–{bounds.max_seconds} 秒"
        return None

    def prompt_data(self) -> str:
        if not self.applied:
            return ""
        values = {item.preference.key: item.preference.model_dump(mode="json")["value"] for item in self.applied}
        return escape(json.dumps(values, ensure_ascii=False), quote=False)


NO_PREFERENCES = ChannelPreferences()
