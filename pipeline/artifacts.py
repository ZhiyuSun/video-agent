"""读取并校验运行目录中的分镜。"""

import json
from pathlib import Path

from schemas import Storyboard, is_valid_target_seconds


def read_storyboard(run_dir: Path) -> Storyboard:
    data = json.loads((run_dir / "storyboard.json").read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not is_valid_target_seconds(data.get("total_seconds")):
        raise ValueError("storyboard.json 缺少有效的 total_seconds")
    return Storyboard.model_validate(data, context={"target_seconds": data["total_seconds"]})
