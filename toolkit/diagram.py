"""在运行时注册示意图工具，并发布校验后的图片。"""

from hashlib import sha256
from pathlib import Path

from pydantic import Field

from toolkit.artifacts import write_atomic, write_shot_record
from toolkit.definition import ExecutionContext, ShotInput, ToolDefinition, ToolSchema
from toolkit.registry import ToolRegistry, ToolSnapshot
from toolkit.sandbox import MAX_CODE_LENGTH, render_diagram


class RenderShotDiagramInput(ShotInput):
    code: str = Field(min_length=1, max_length=MAX_CODE_LENGTH, description="保存 out.png 的 Python 绘图代码")


class RenderShotDiagramOutput(ToolSchema):
    path: str = Field(pattern=r"^images/shot_\d+\.png$")
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


def _render_shot_diagram(args: RenderShotDiagramInput, ctx: ExecutionContext) -> dict[str, object]:
    relative_path = f"images/shot_{args.shot:02d}.png"
    image = ctx.path(relative_path)
    manifest = ctx.path("images.json")
    render_manifest = ctx.path("render.json")
    content = render_diagram(args.code, sandbox_dir=ctx.path("sandbox"))
    digest = sha256(content).hexdigest()

    image.parent.mkdir(exist_ok=True)
    render_manifest.unlink(missing_ok=True)
    write_atomic(image, content)
    write_shot_record(manifest, {
        "shot": args.shot, "path": relative_path, "status": "success", "source": "diagram",
        "cost": 0.0, "currency": None, "sha256": digest,
    }, shot_count=len(ctx.storyboard.shots))
    return {"path": relative_path, "sha256": digest}


RENDER_SHOT_DIAGRAM = ToolDefinition(
    version=1,
    name="render_shot_diagram",
    description="执行 Python 绘图代码，为指定镜头替换一张示意图。",
    input_model=RenderShotDiagramInput,
    output_model=RenderShotDiagramOutput,
    handler=_render_shot_diagram,
    risk="local_write",
)


def diagram_snapshot(run_dir: Path) -> ToolSnapshot:
    # 已审片的 run 仍可绘图，原快照中的媒体工具版本保持固定。
    registry = ToolRegistry()
    registry.register(RENDER_SHOT_DIAGRAM)
    routes = {RENDER_SHOT_DIAGRAM.name: RENDER_SHOT_DIAGRAM.version}
    return registry.snapshot(routes, run_dir=run_dir, manifest_name="diagram_tools.json")
