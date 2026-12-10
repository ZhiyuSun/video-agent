"""跨 run 复用已落盘、校验通过的图片和配音。"""

import hashlib
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Generic, Literal, Protocol, TypeVar

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, ValidationError

from toolkit.artifacts import write_atomic

CACHE_ROOT = Path(__file__).resolve().parents[1] / "cache"
CACHE_VERSION = 1
MediaKind = Literal["image", "voice"]
_SUFFIXES = {"image": ".png", "voice": ".mp3"}
Metadata = TypeVar("Metadata", covariant=True)


class GeneratedMedia(Protocol[Metadata]):
    @property
    def content(self) -> bytes: ...

    @property
    def metadata(self) -> Metadata: ...


class CacheEntry(BaseModel, Generic[Metadata]):
    model_config = ConfigDict(strict=True, extra="forbid", allow_inf_nan=False)

    generated_at: AwareDatetime
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")
    metadata: Metadata


def cache_key(payload: dict) -> str:
    canonical = json.dumps(
        {"cache_version": CACHE_VERSION, "payload": payload},
        sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


class MediaCache:
    def __init__(self, root: Path | None = None) -> None:
        self.root = CACHE_ROOT if root is None else root

    def lookup(
        self,
        kind: MediaKind,
        payload: dict,
        entry_type: type[CacheEntry[Metadata]],
    ) -> tuple[bytes, Metadata] | None:
        asset, manifest = self._paths(kind, payload)
        try:
            entry = entry_type.model_validate_json(manifest.read_bytes())
            content = asset.read_bytes()
        except (FileNotFoundError, ValidationError):
            return None
        if content and hashlib.sha256(content).hexdigest() == entry.sha256:
            return content, entry.metadata
        return None

    def store(
        self,
        kind: MediaKind,
        payload: dict,
        entry_type: type[CacheEntry[Metadata]],
        result: GeneratedMedia[Metadata],
    ) -> None:
        asset, manifest = self._paths(kind, payload)
        entry = entry_type(
            generated_at=datetime.now(UTC),
            sha256=hashlib.sha256(result.content).hexdigest(),
            metadata=result.metadata,
        )
        asset.parent.mkdir(parents=True, exist_ok=True)
        # 元数据最后发布。中途退出留下的旧元数据会因哈希不匹配而失效。
        write_atomic(asset, result.content)
        write_atomic(manifest, (entry.model_dump_json(indent=2) + "\n").encode("utf-8"))

    def _paths(self, kind: MediaKind, payload: dict) -> tuple[Path, Path]:
        key = cache_key(payload)
        folder = self.root / kind
        return folder / (key + _SUFFIXES[kind]), folder / (key + ".json")
