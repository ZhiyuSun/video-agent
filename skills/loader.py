"""Discover Skill metadata and load the selected Markdown file on demand."""

from dataclasses import dataclass
from hashlib import sha256
from io import BytesIO
from pathlib import Path
import re
from typing import BinaryIO

import yaml

SKILLS_ROOT = Path(__file__).resolve().parent
_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    path: Path
    workflow: str = "highlights"


@dataclass(frozen=True)
class LoadedSkill:
    body: str
    size_bytes: int
    sha256: str


def _read_header(stream: BinaryIO, path: Path) -> Skill:
    if stream.readline().rstrip(b"\r\n") != b"---":
        raise ValueError(f"{path}: SKILL.md 缺少 YAML frontmatter")
    lines = []
    for line in stream:
        if line.rstrip(b"\r\n") == b"---":
            break
        lines.append(line)
    else:
        raise ValueError(f"{path}: YAML frontmatter 缺少结束分隔线")
    try:
        data = yaml.safe_load(b"".join(lines).decode("utf-8"))
    except (UnicodeError, yaml.YAMLError) as exc:
        raise ValueError(f"{path}: YAML frontmatter 无效") from exc
    if not isinstance(data, dict):
        raise ValueError(f"{path}: frontmatter 须为 YAML 对象")
    name, description = data.get("name"), data.get("description")
    if not isinstance(name, str) or len(name) > 64 or not _NAME.fullmatch(name) or name != path.parent.name:
        raise ValueError(f"{path}: name 须为 1–64 位小写字母、数字或单连字符，并与目录名一致")
    if not isinstance(description, str) or not description.strip() or len(description) > 1024:
        raise ValueError(f"{path}: description 须为 1–1024 字的非空文本")
    metadata = data.get("metadata", {})
    if not isinstance(metadata, dict):
        raise ValueError(f"{path}: metadata 须为 YAML 对象")
    workflow = metadata.get("workflow", "highlights")
    if not isinstance(workflow, str) or not _NAME.fullmatch(workflow):
        raise ValueError(f"{path}: metadata.workflow 须使用小写字母、数字或单连字符")
    return Skill(name, description.strip(), path, workflow)


def scan_skills(root: Path = SKILLS_ROOT) -> dict[str, Skill]:
    catalog = {}
    for directory in sorted(root.iterdir()):
        if not directory.is_dir() or directory.name.startswith((".", "__")):
            continue
        path = directory / "SKILL.md"
        if directory.is_symlink() or path.is_symlink():
            raise ValueError(f"{path}: Skill 须为目录中的实体文件")
        with path.open("rb") as stream:
            skill = _read_header(stream, path)
        catalog[skill.name] = skill
    if not catalog:
        raise ValueError(f"{root}: 未发现可用的 Skill")
    return catalog


def load_skill(skill: Skill) -> LoadedSkill:
    content = skill.path.read_bytes()
    stream = BytesIO(content)
    if _read_header(stream, skill.path) != skill:
        raise ValueError(f"{skill.path}: 目录信息已变更，请重新加载 Skill 目录")
    body = stream.read().decode("utf-8").strip()
    if not body:
        raise ValueError(f"{skill.path}: Skill 正文不能为空")
    return LoadedSkill(body, len(content), sha256(content).hexdigest())
