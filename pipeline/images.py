"""按分镜生成 16:9 PNG，并逐镜落盘记录。"""

import argparse
import json
import sys
from dataclasses import asdict
from pathlib import Path
from tempfile import NamedTemporaryFile

import httpx

from schemas import Storyboard
from tools.image import MODEL, ImageMetadata, ImageToolError, MiniMaxImageTool


def _write_atomic(path: Path, content: bytes) -> None:
    with NamedTemporaryFile(dir=path.parent, delete=False) as temporary:
        temporary_path = Path(temporary.name)
        try:
            temporary.write(content)
            temporary.close()
            temporary_path.replace(path)
        finally:
            temporary_path.unlink(missing_ok=True)


def generate_run_images(run_dir: Path, *, storyboard: Storyboard, tool: MiniMaxImageTool) -> bool:
    image_dir = run_dir / "images"
    image_dir.mkdir(exist_ok=True)
    manifest = run_dir / "images.json"
    records: list[dict] = []
    all_succeeded = True

    for shot in storyboard.shots:
        seed = shot.shot
        path = image_dir / f"shot_{shot.shot:02d}.png"
        record = {"shot": shot.shot, "prompt": shot.visual}
        try:
            result = tool.generate(shot.visual, seed=seed)
        except ImageToolError as exc:
            all_succeeded = False
            metadata = exc.metadata or ImageMetadata(
                model=MODEL, seed=seed, trace_id=exc.trace_id, cost_usd=None
            )
            record.update(
                status="failed", path=None, error_code=exc.code, provider_code=exc.provider_code,
                http_status=exc.http_status, **asdict(metadata),
            )
        else:
            _write_atomic(path, result.content)
            record.update(
                status="success", path=path.relative_to(run_dir).as_posix(), **asdict(result.metadata)
            )

        records.append(record)
        _write_atomic(manifest, (json.dumps({"shots": records}, ensure_ascii=False, indent=2) + "\n").encode())

    return all_succeeded


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path, help="包含 storyboard.json 的运行目录")
    args = parser.parse_args(argv)

    try:
        data = json.loads((args.run_dir / "storyboard.json").read_text(encoding="utf-8"))
        if not isinstance(data, dict) or type(data.get("total_seconds")) is not int or data["total_seconds"] <= 0:
            parser.error("storyboard.json 缺少有效的 total_seconds")
        storyboard = Storyboard.model_validate(data, context={"target_seconds": data["total_seconds"]})
    except (OSError, ValueError) as exc:
        parser.error(f"无法读取分镜（{type(exc).__name__}）")

    with httpx.Client(timeout=httpx.Timeout(90.0, connect=10.0)) as client:
        try:
            tool = MiniMaxImageTool.from_env(client=client)
        except ImageToolError as exc:
            print(f"MiniMax 配置失败（{exc.code}），请检查 MINIMAX_API_KEY 和 MINIMAX_BASE_URL", file=sys.stderr)
            return 2
        succeeded = generate_run_images(args.run_dir, storyboard=storyboard, tool=tool)

    print(f"{'出图完成' if succeeded else '部分或全部镜头出图失败'}，记录见 {args.run_dir / 'images.json'}")
    return 0 if succeeded else 1


if __name__ == "__main__":
    raise SystemExit(main())
