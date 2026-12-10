"""在运行目录内写入视频工具的产物和逐镜记录。"""

import json
from pathlib import Path
from tempfile import NamedTemporaryFile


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
