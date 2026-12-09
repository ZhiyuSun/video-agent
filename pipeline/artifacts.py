"""分镜素材管线共同使用的运行目录读写。"""

import json
from pathlib import Path
from tempfile import NamedTemporaryFile

from schemas import Storyboard, is_valid_target_seconds


def read_storyboard(run_dir: Path) -> Storyboard:
    data = json.loads((run_dir / "storyboard.json").read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not is_valid_target_seconds(data.get("total_seconds")):
        raise ValueError("storyboard.json 缺少有效的 total_seconds")
    return Storyboard.model_validate(data, context={"target_seconds": data["total_seconds"]})


def write_atomic(path: Path, content: bytes) -> None:
    with NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
        temporary_path = Path(temporary.name)
        try:
            temporary.write(content)
            temporary.close()
            temporary_path.replace(path)
        finally:
            temporary_path.unlink(missing_ok=True)


def read_shot_manifest(path: Path) -> list[dict]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))["shots"]
    except FileNotFoundError:
        return []


def write_shot_record(path: Path, record: dict, *, shot_count: int) -> None:
    records = {item["shot"]: item for item in read_shot_manifest(path) if 1 <= item["shot"] <= shot_count}
    records[record["shot"]] = record
    content = json.dumps({"shots": [records[shot] for shot in sorted(records)]}, ensure_ascii=False, indent=2) + "\n"
    write_atomic(path, content.encode("utf-8"))
