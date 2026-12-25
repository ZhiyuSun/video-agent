"""工具版本注册与运行目录中的固定快照。"""

import hashlib
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from types import MappingProxyType
from typing import Any

from toolkit.definition import ToolDefinition
from tools.ffmpeg import resolve_run_path


class ToolSnapshotError(ValueError):
    """运行的工具快照无法加载或验证。"""


@dataclass(frozen=True)
class ToolSnapshot:
    run_dir: Path
    tools: Mapping[str, ToolDefinition[Any, Any, Any]]

    def __post_init__(self) -> None:
        object.__setattr__(self, "tools", MappingProxyType(dict(self.tools)))

    def provider_tools(self) -> list[dict]:
        return [tool.to_model_tool() for tool in self.tools.values()]

    def _manifest(self) -> dict:
        records = []
        for name, tool in sorted(self.tools.items()):
            schema = json.dumps(
                tool.input_model.model_json_schema(), ensure_ascii=False, sort_keys=True, separators=(",", ":"),
            )
            records.append({
                "name": name,
                "version": tool.version,
                "input_schema_sha256": hashlib.sha256(schema.encode("utf-8")).hexdigest(),
            })
        return {"tools": records}


class ToolRegistry:
    def __init__(self) -> None:
        self._definitions: dict[tuple[str, int], ToolDefinition[Any, Any, Any]] = {}

    def register(self, tool: ToolDefinition[Any, Any, Any]) -> None:
        if not tool.name or type(tool.version) is not int or tool.version < 1:
            raise ValueError("工具必须有名称和正整数版本")
        key = (tool.name, tool.version)
        if key in self._definitions:
            raise ValueError(f"工具已注册：{tool.name} v{tool.version}")
        self._definitions[key] = tool

    def snapshot(
        self, routes: Mapping[str, int], *, run_dir: Path, manifest_name: str = "tools.json",
    ) -> ToolSnapshot:
        run_dir = run_dir.resolve(strict=True)
        path = run_dir / manifest_name
        resolve_run_path(run_dir, path)
        try:
            return self._load(path)
        except FileNotFoundError:
            pass

        snapshot = self._select(routes, run_dir=run_dir)
        # 先完整写入再发布。两个进程同时打开同一 run 时，只有一个能固定其版本。
        with TemporaryDirectory(dir=run_dir, prefix=".tool-snapshot-") as scratch:
            candidate = Path(scratch) / path.name
            candidate.write_text(json.dumps(snapshot._manifest(), ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            try:
                os.link(candidate, path)
            except FileExistsError:
                return self._load(path)
        return snapshot

    def _select(self, routes: Mapping[str, int], *, run_dir: Path) -> ToolSnapshot:
        selected = {}
        for name, version in routes.items():
            tool = self._definitions.get((name, version))
            if tool is None:
                raise ToolSnapshotError(f"缺少工具版本：{name} v{version}")
            selected[name] = tool
        return ToolSnapshot(run_dir, selected)

    def _load(self, path: Path) -> ToolSnapshot:
        try:
            manifest = json.loads(path.read_text(encoding="utf-8"))
            routes = {}
            for record in manifest["tools"]:
                name, version = record["name"], record["version"]
                if not isinstance(name, str) or type(version) is not int:
                    raise TypeError("无效的工具名或版本")
                routes[name] = version
        except (ValueError, KeyError, TypeError) as exc:
            raise ToolSnapshotError(f"{path.name} 格式无效") from exc
        snapshot = self._select(routes, run_dir=path.parent)
        if snapshot._manifest() != manifest:
            raise ToolSnapshotError(f"{path.name} 与已注册的工具版本或 Input Schema 不一致")
        return snapshot
