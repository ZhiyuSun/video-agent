"""三种视频工具的模型契约与逐镜处理。"""

from dataclasses import asdict
from functools import partial
from getpass import getuser
from pathlib import Path
from typing import Annotated

from pydantic import Field, StringConstraints

from runtime.redaction import run_redactor
from toolkit.artifacts import write_atomic, write_shot_record
from toolkit.cache import CacheEntry
from toolkit.composition import render_run
from toolkit.definition import ExecutionContext, ShotInput, ToolDefinition, ToolSchema
from toolkit.registry import ToolRegistry, ToolSnapshot
from toolkit.runtime import ToolRuntime
from toolkit.voice_tasks import VoiceTasks
from tools.image import MODEL as IMAGE_MODEL
from tools.image import ImageMetadata, ImageToolError, image_payload
from tools.minimax import Currency
from tools.tts import MODEL as VOICE_MODEL
from tools.tts import GeneratedSpeech, TTSToolError, VoiceMetadata, VoiceTaskError, async_voice_payload, voice_payload

VOICE_ID = "Chinese (Mandarin)_Lyrical_Voice"
IMAGE_SEED = 1


class GenerateShotImageInput(ShotInput):
    prompt: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=1500)] = Field(
        description="本镜的画面描述，写明主体、动作和场景。",
    )


class SynthesizeShotVoiceInput(ShotInput):
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=9999)] = Field(
        description="本镜实际朗读的旁白。",
    )


class RenderVideoInput(ToolSchema):
    pass


RunRelativePath = Annotated[str, Field(pattern=r"^[\w-]+(?:/[\w-]+)*\.[a-z0-9]+$")]


class PaidMediaOutput(ToolSchema):
    path: RunRelativePath
    cost: float | None = Field(ge=0)
    currency: Currency | None
    cached: bool


class GenerateShotImageOutput(PaidMediaOutput):
    pass


class SynthesizeShotVoiceOutput(PaidMediaOutput):
    duration_seconds: float = Field(gt=0)


class RenderVideoOutput(ToolSchema):
    path: RunRelativePath
    actual_duration_seconds: float = Field(gt=0)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")


def _directed_image_prompt(args: GenerateShotImageInput, ctx: ExecutionContext) -> str:
    storyboard = ctx.storyboard
    redact = run_redactor()
    if "cast" not in storyboard.model_fields_set:
        # 旧分镜继续使用原提示词，从而能复用已付费的缓存。
        return redact(f"{storyboard.style}\n{args.prompt}\n画面中不要出现任何文字。")

    sections = [f"全片画风：{storyboard.style}"]
    characters = storyboard.characters_for(storyboard.shots[args.shot - 1])
    if characters:
        appearances = "\n".join(f"{character.name}：{character.appearance}" for character in characters)
        sections.append(f"本镜角色设定，保持以下外观：\n{appearances}")
    sections.extend((
        f"本镜画面：{args.prompt}",
        "本镜的主体和动作沿用全片画风与角色外观。画面中不要出现文字、字母、数字、印章、水印、标志或边框。",
    ))
    return redact("\n".join(sections))


def generate_shot_image(
    args: GenerateShotImageInput, ctx: ExecutionContext, *, hit: tuple[bytes, ImageMetadata] | None = None,
) -> dict[str, object]:
    client = ctx.image_client
    relative_path = f"images/shot_{args.shot:02d}.png"
    path = ctx.path(relative_path)
    manifest = ctx.path("images.json")
    render_manifest = ctx.path("render.json")
    path.parent.mkdir(exist_ok=True)
    prompt = _directed_image_prompt(args, ctx)
    record = {"shot": args.shot, "prompt": prompt}

    try:
        if hit is None:
            if client is None:
                raise ImageToolError(code="config_missing")
            result = client.generate(prompt, seed=IMAGE_SEED)
            if ctx.media_cache is not None:
                ctx.media_cache.store("image", image_payload(prompt, seed=IMAGE_SEED), CacheEntry[ImageMetadata], result)
            content, metadata = result.content, result.metadata
        else:
            content, metadata = hit
    except ImageToolError as exc:
        metadata = exc.metadata or ImageMetadata(model=IMAGE_MODEL, seed=IMAGE_SEED, trace_id=exc.trace_id)
        record.update(
            status="failed", path=None, error_code=exc.code, provider_code=exc.provider_code,
            http_status=exc.http_status, **asdict(metadata),
        )
        write_shot_record(manifest, record, shot_count=len(ctx.storyboard.shots))
        raise

    render_manifest.unlink(missing_ok=True)
    write_atomic(path, content)
    cached = hit is not None
    record.update(status="cached" if cached else "success", path=relative_path, **asdict(metadata))
    if cached:
        record["cost"] = 0.0
    write_shot_record(manifest, record, shot_count=len(ctx.storyboard.shots))
    return {"path": relative_path, "cost": record["cost"], "currency": metadata.currency, "cached": cached}


def synthesize_shot_voice(
    args: SynthesizeShotVoiceInput, ctx: ExecutionContext, *, hit: tuple[bytes, VoiceMetadata] | None = None,
) -> dict[str, object]:
    client = ctx.voice_client
    manifest = ctx.path("voice.json")
    ctx.path(f"audio/shot_{args.shot:02d}.mp3").parent.mkdir(exist_ok=True)
    ctx.path("render.json")
    if ctx.async_voice and hit is None:
        tasks = _voice_tasks(args, ctx)
        return tasks.submit(partial(_publish_async_voice, args, ctx, tasks))
    try:
        if hit is None:
            if client is None:
                raise TTSToolError(code="config_missing")
            text = run_redactor()(args.text)
            result = client.synthesize(text, voice_id=VOICE_ID)
            if ctx.media_cache is not None:
                ctx.media_cache.store("voice", voice_payload(text, voice_id=VOICE_ID), CacheEntry[VoiceMetadata], result)
            content, metadata = result.content, result.metadata
        else:
            content, metadata = hit
    except TTSToolError as exc:
        record = _voice_record(args, ctx)
        record.update(
            status="failed", path=None, actual_seconds=None, delta_seconds=None,
            model=VOICE_MODEL, trace_id=exc.trace_id, audio_length_ms=None,
            usage_characters=None, cost=None, currency=None,
            error_code=exc.code, provider_code=exc.provider_code, http_status=exc.http_status,
        )
        write_shot_record(manifest, record, shot_count=len(ctx.storyboard.shots))
        raise

    return _save_voice(args, ctx, content, metadata, cached=hit is not None)


def _voice_record(args: SynthesizeShotVoiceInput, ctx: ExecutionContext) -> dict:
    return {
        "shot": args.shot, "narration": args.text, "voice_id": VOICE_ID,
        "storyboard_seconds": ctx.storyboard.shots[args.shot - 1].seconds,
    }


def _save_voice(
    args: SynthesizeShotVoiceInput, ctx: ExecutionContext, content: bytes, metadata: VoiceMetadata,
    *, cached: bool = False,
) -> dict[str, object]:
    relative_path = f"audio/shot_{args.shot:02d}.mp3"
    path = ctx.path(relative_path)
    manifest = ctx.path("voice.json")
    record = _voice_record(args, ctx)
    path.parent.mkdir(exist_ok=True)
    length_ms = metadata.audio_length_ms
    ctx.path("render.json").unlink(missing_ok=True)
    write_atomic(path, content)
    record.update(
        status="cached" if cached else "success", path=relative_path, actual_seconds=length_ms / 1000,
        delta_seconds=(length_ms - record["storyboard_seconds"] * 1000) / 1000,
        **asdict(metadata),
    )
    if not metadata.subtitles:
        record.pop("subtitles")
    if cached:
        record["cost"] = 0.0
    write_shot_record(manifest, record, shot_count=len(ctx.storyboard.shots))
    return {
        "path": relative_path, "duration_seconds": length_ms / 1000,
        "cost": record["cost"], "currency": metadata.currency, "cached": cached,
    }


def _voice_tasks(args: SynthesizeShotVoiceInput, ctx: ExecutionContext) -> VoiceTasks:
    return VoiceTasks(ctx, shot=args.shot, text=run_redactor()(args.text), voice_id=VOICE_ID)


def _publish_async_voice(
    args: SynthesizeShotVoiceInput, ctx: ExecutionContext, tasks: VoiceTasks, result: GeneratedSpeech,
) -> dict[str, object]:
    output = _save_voice(args, ctx, result.content, result.metadata)
    if ctx.media_cache is not None:
        ctx.media_cache.store("voice", tasks.payload, CacheEntry[VoiceMetadata], result)
    return output


def _resume_voice(args: SynthesizeShotVoiceInput, ctx: ExecutionContext):
    if ctx.async_voice or ctx.voice_resume_task_id is not None:
        tasks = _voice_tasks(args, ctx)
        return tasks.prepare(partial(_publish_async_voice, args, ctx, tasks))
    if ctx.path("voice_tasks.json").exists():
        def require_async():
            raise VoiceTaskError(code="voice_task_mismatch")
        return require_async
    return None


def render_video(args: RenderVideoInput, ctx: ExecutionContext) -> dict[str, object]:
    if ctx.renderer is None:
        raise RuntimeError("ExecutionContext 缺少渲染器")
    result = render_run(ctx.storyboard, renderer=ctx.renderer)
    return {
        "path": result["path"],
        "actual_duration_seconds": result["actual_duration_seconds"],
        "sha256": result["sha256"],
    }


def _cached_image(args: GenerateShotImageInput, ctx: ExecutionContext):
    if ctx.media_cache is not None:
        prompt = _directed_image_prompt(args, ctx)
        hit = ctx.media_cache.lookup("image", image_payload(prompt, seed=IMAGE_SEED), CacheEntry[ImageMetadata])
        if hit is not None:
            return partial(generate_shot_image, args, ctx, hit=hit)
    return None


def _cached_voice(args: SynthesizeShotVoiceInput, ctx: ExecutionContext):
    if ctx.media_cache is not None:
        text = run_redactor()(args.text)
        if ctx.async_voice and ctx.path("voice_tasks.json").exists():
            tasks = _voice_tasks(args, ctx)
            if tasks.attempts and tasks.attempts[-1].status != "succeeded":
                return None
        payload = async_voice_payload if ctx.async_voice else voice_payload
        hit = ctx.media_cache.lookup("voice", payload(text, voice_id=VOICE_ID), CacheEntry[VoiceMetadata])
        if hit is not None:
            return partial(synthesize_shot_voice, args, ctx, hit=hit)
    return None


GENERATE_SHOT_IMAGE = ToolDefinition(
    version=1,
    name="generate_shot_image",
    description="为当前分镜的指定镜头生成并保存一张图片。",
    input_model=GenerateShotImageInput,
    output_model=GenerateShotImageOutput,
    handler=generate_shot_image,
    risk="paid",
    cached_handler=_cached_image,
)
SYNTHESIZE_SHOT_VOICE = ToolDefinition(
    version=1,
    name="synthesize_shot_voice",
    description="为当前分镜的指定镜头合成并保存一段旁白。",
    input_model=SynthesizeShotVoiceInput,
    output_model=SynthesizeShotVoiceOutput,
    handler=synthesize_shot_voice,
    risk="paid",
    cached_handler=_cached_voice,
    resume_handler=_resume_voice,
)
RENDER_VIDEO = ToolDefinition(
    version=1,
    name="render_video",
    description="用当前分镜已保存的素材合成并验证 MP4。",
    input_model=RenderVideoInput,
    output_model=RenderVideoOutput,
    handler=render_video,
    risk="local_write",
)

MEDIA_TOOLS = {tool.name: tool for tool in (GENERATE_SHOT_IMAGE, SYNTHESIZE_SHOT_VOICE, RENDER_VIDEO)}


def start_media_run(
    run_dir: Path, *, paid_call_limit: int | None = None, approved_by: str | None = None,
) -> tuple[ToolRuntime, ToolSnapshot]:
    registry = ToolRegistry()
    for tool in MEDIA_TOOLS.values():
        registry.register(tool)
    routes = {name: tool.version for name, tool in MEDIA_TOOLS.items()}
    if paid_call_limit is not None and approved_by is None:
        approved_by = getuser()
    return ToolRuntime(paid_call_limit=paid_call_limit, approved_by=approved_by), registry.snapshot(routes, run_dir=run_dir)
