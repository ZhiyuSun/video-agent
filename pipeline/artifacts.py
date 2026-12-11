"""读取并校验运行目录中的分镜。"""

import json
from pathlib import Path

from schemas import Storyboard, is_valid_target_seconds


def read_storyboard(run_dir: Path, *, filename: str = "storyboard.json") -> Storyboard:
    data = json.loads((run_dir / filename).read_text(encoding="utf-8"))
    if not isinstance(data, dict) or not is_valid_target_seconds(data.get("total_seconds")):
        raise ValueError(f"{filename} 缺少有效的 total_seconds")
    context = {"target_seconds": data["total_seconds"]}
    if "style" not in data:
        # 旧产物没有统一画风，且旁白已按当时的预算通过验证。
        context["legacy_artifact"] = True
        storyboard = Storyboard.model_validate(
            dict(data, style="保持全片统一的色调、光线和构图"), context=context,
        )
        storyboard.model_fields_set.discard("style")
        return storyboard
    return Storyboard.model_validate(data, context=context)
