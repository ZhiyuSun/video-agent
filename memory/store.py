"""在本地 Markdown 中保存频道偏好，按审批时间选出当前生效的版本。"""

import hashlib
import re
from collections.abc import Iterator
from datetime import UTC, datetime
from getpass import getuser
from pathlib import Path
from typing import Literal, TextIO
from uuid import uuid4

import yaml
from pydantic import AwareDatetime, Field, model_validator

from runtime.redaction import redact_text_values, run_redactor
from toolkit.artifacts import write_atomic
from toolkit.audit import open_audit

from .preferences import CHANNEL_NAME, ENTRY_ID, AppliedPreference, ChannelPreferences, PreferenceValue, StrictModel

ROOT = Path(__file__).resolve().parent / "channels"


class Stamp(StrictModel):
    by: str
    at: AwareDatetime


class RunFeedback(StrictModel):
    run_id: str = Field(min_length=1, max_length=128)
    feedback: str = Field(min_length=1, max_length=500)


class MemoryEntry(StrictModel):
    type: Literal["Preference"] = "Preference"
    preference: PreferenceValue
    status: Literal["proposed", "approved"]
    source: Literal["user"] | RunFeedback
    generated: Stamp
    verified: Stamp | None = None

    @model_validator(mode="after")
    def check_verification(self) -> "MemoryEntry":
        if (self.status == "approved") != (self.verified is not None):
            raise ValueError("只有 approved 记录必须有 verified")
        if self.verified is not None and self.verified.at < self.generated.at:
            raise ValueError("验证时间不能早于生成时间")
        return self


def _stamp(actor: str) -> Stamp:
    return Stamp(by=actor, at=datetime.now(UTC))


def _document(entry: MemoryEntry) -> bytes:
    data = entry.model_dump()
    data = {"type": data.pop("type"), **data.pop("preference"), **data}
    return ("---\n" + yaml.safe_dump(data, allow_unicode=True, sort_keys=False) + "---\n").encode("utf-8")


def _read(path: Path) -> tuple[MemoryEntry, str]:
    content = path.read_bytes()
    doc = content.decode("utf-8")
    frontmatter, end, _ = doc.removeprefix("---\n").partition("\n---\n")
    if not doc.startswith("---\n") or not end:
        raise ValueError(f"偏好文件缺少 YAML 头：{path.name}")
    try:
        fields = yaml.safe_load(frontmatter)
    except yaml.YAMLError as exc:
        raise ValueError(f"偏好文件的 YAML 无效：{path.name}") from exc
    if not isinstance(fields, dict) or not {"key", "value", "type"} <= fields.keys() or "preference" in fields:
        raise ValueError(f"偏好文件缺少 key 或 value：{path.name}")
    fields["preference"] = {key: fields.pop(key) for key in ("key", "value")}
    entry = MemoryEntry.model_validate(fields)
    return entry, hashlib.sha256(content).hexdigest()


class ChannelMemory:
    def __init__(self, channel: str, *, root: Path = ROOT) -> None:
        if not re.fullmatch(CHANNEL_NAME, channel):
            raise ValueError("频道名只接受字母、数字、汉字、下划线或连字符，长度 1–64")
        self.channel = channel
        self.directory = root.resolve() / channel
        if self.directory.is_symlink():
            raise ValueError("频道目录不能是符号链接")

    def _path(self, name: str) -> Path:
        path = self.directory / name
        if path.is_symlink():
            raise ValueError(f"频道文件不能是符号链接：{name}")
        return path

    def _entries(self) -> Iterator[tuple[str, MemoryEntry, str]]:
        for path in sorted(self.directory.glob("*.md")):
            if re.fullmatch(ENTRY_ID, path.stem):
                yield path.stem, *_read(self._path(path.name))

    def snapshot(self) -> ChannelPreferences:
        if not self.directory.exists():
            return ChannelPreferences(channel=self.channel)
        with open_audit(self._path("log.md")):
            latest: dict[str, tuple[datetime, AppliedPreference]] = {}
            for entry_id, entry, digest in self._entries():
                if entry.status != "approved" or entry.verified is None:
                    continue
                key = entry.preference.key
                old = latest.get(key)
                if old is None or entry.verified.at >= old[0]:
                    latest[key] = (entry.verified.at, AppliedPreference(
                        id=entry_id, sha256=digest, preference=entry.preference,
                    ))
        return ChannelPreferences(channel=self.channel, applied=tuple(latest[key][1] for key in sorted(latest)))

    def _save(self, entry_id: str, entry: MemoryEntry, log: TextIO, stamp: Stamp, action: str) -> None:
        data = entry.model_dump(mode="json")
        if redact_text_values(data, run_redactor()) != data:
            raise ValueError("偏好记录包含已知 API 密钥，已拒绝写入")
        write_atomic(self._path(f"{entry_id}.md"), _document(entry))
        lines = ['---\nokf_version: "0.2"\n---\n', "# 频道偏好\n"]
        lines.extend(f"- [{item.preference.key}]({item_id}.md) · {item.status}" for item_id, item, _ in self._entries())
        write_atomic(self._path("index.md"), ("\n".join(lines) + "\n").encode("utf-8"))
        if log.tell() == 0:
            log.write("# 频道偏好更新日志\n\n")
        log.write(f"- {stamp.at.isoformat()} · {action} · {stamp.by} · [{entry.preference.key}]({entry_id}.md)\n")
        log.flush()

    def add(
        self, preference: PreferenceValue, *, source: Literal["user"] | RunFeedback = "user", model: str | None = None,
    ) -> str:
        approved = source == "user"
        stamp = _stamp(f"user:{getuser()}" if approved else f"model:{model or 'unknown'}")
        entry = MemoryEntry(
            preference=preference, status="approved" if approved else "proposed",
            source=source, generated=stamp, verified=stamp if approved else None,
        )
        self.directory.mkdir(parents=True, exist_ok=True)
        entry_id = uuid4().hex
        with open_audit(self._path("log.md")) as log:
            self._save(entry_id, entry, log, stamp, "set" if approved else "propose")
        return entry_id

    def approve(self, entry_id: str) -> None:
        if not re.fullmatch(ENTRY_ID, entry_id):
            raise ValueError("偏好 ID 无效")
        path = self._path(f"{entry_id}.md")
        if not path.is_file():
            raise ValueError(f"当前频道没有偏好 {entry_id}")
        with open_audit(self._path("log.md")) as log:
            entry, _ = _read(path)
            if entry.status == "approved":
                return
            stamp = _stamp(f"user:{getuser()}")
            approved = entry.model_copy(update={"status": "approved", "verified": stamp})
            self._save(entry_id, approved, log, stamp, "approve")


def load_channel(channel: str | None) -> ChannelPreferences:
    return ChannelMemory(channel).snapshot() if channel is not None else ChannelPreferences()
