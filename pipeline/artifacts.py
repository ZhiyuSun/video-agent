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


def write_shot_manifest(path: Path, records: list[dict]) -> None:
    content = json.dumps({"shots": records}, ensure_ascii=False, indent=2) + "\n"
    write_atomic(path, content.encode("utf-8"))
