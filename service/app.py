"""切片和主题成片共用一个串行 worker。"""

import fcntl
import json
import os
import re
from asyncio import sleep
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from functools import partial
from hmac import compare_digest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from typing import Annotated
from uuid import uuid4

from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.sse import EventSourceResponse, ServerSentEvent
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from pipeline.clips import create_clips
from pipeline.animation import (
    AnimationPipelineError, MAX_ANIMATION_SECONDS, MIN_ANIMATION_SECONDS, produce_animation,
)
from pipeline.highlights import propose_highlights
from skills.loader import scan_skills
from pipeline.transcript import transcribe_run
from pipeline.video import generate_video
from runtime.gateway import ModelGateway
from runtime.storyboard_run import run_storyboard
from runtime.token_count import TOKENIZER_NAME, load_token_counter
from toolkit.artifacts import write_run_record
from tools.ffmpeg import FFmpeg

from .admission import UPLOAD_FORMATS, Admission, probe_upload, save_upload
from .jobs import (
    RUN_ID, TERMINAL, JobFailed, JobWorker, Report, read_progress, read_status, read_submission, recover_interrupted,
    set_status,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
CLIP_NAME = re.compile(r"clip_\d{2}\.mp4")
MAX_TOPIC_BYTES = 8192


class VideoRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    topic: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    seconds: int = Field(ge=15, le=60)


class AnimationRequest(VideoRequest):
    seconds: int = Field(ge=MIN_ANIMATION_SECONDS, le=MAX_ANIMATION_SECONDS)


async def read_video_request(request: Request, *, animation: bool = False) -> VideoRequest:
    if request.headers.get("content-type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise HTTPException(415, "请提交 JSON")
    body = bytearray()
    try:
        async for chunk in request.stream():
            if len(body) + len(chunk) > MAX_TOPIC_BYTES:
                raise HTTPException(413, "主题请求过大")
            body.extend(chunk)
    except ClientDisconnect:
        raise HTTPException(400, "提交已中断") from None
    try:
        schema = AnimationRequest if animation else VideoRequest
        return schema.model_validate_json(body)
    except ValidationError:
        limit = MAX_ANIMATION_SECONDS if animation else 60
        raise HTTPException(422, f"主题需为 1–200 字，时长需为 15–{limit} 的整数秒") from None


def process_video(run_dir: Path, report: Report, *, topic: str, seconds: int) -> list[dict]:
    report("storyboarding")
    result = run_storyboard(topic, seconds, thinking="enabled", run_dir=run_dir)
    if result.status != "success":
        raise JobFailed(f"分镜生成失败（{result.status}）")
    if result.storyboard is None or len(result.storyboard.shots) > 8:
        raise JobFailed("主题成片最多支持 8 镜，请缩小主题范围后重试。")
    generate_video(
        run_dir, report=report, thinking="disabled", sync_voice=os.environ.get("VIDEO_AGENT_SYNC_VOICE") == "1",
    )
    return []


def process_animation(run_dir: Path, report: Report, *, topic: str, seconds: int) -> list[dict]:
    try:
        produce_animation(topic, seconds, run_dir=run_dir, report=report,
                          sync_voice=os.environ.get("VIDEO_AGENT_SYNC_VOICE") == "1")
    except AnimationPipelineError as exc:
        raise JobFailed(str(exc)) from exc
    return []


def process_clip(run_dir: Path, report: Report) -> list[dict]:
    video = run_dir / "source.video"
    renderer = FFmpeg(run_dir, clip_input_formats=UPLOAD_FORMATS)
    report("transcribing")
    renderer.check_requirements()
    transcribe_run(video, renderer=renderer, model="base", language="zh")
    report("highlighting")
    gateway = ModelGateway("highlights", thinking="disabled")

    def billing():
        return [attempt for route in gateway.last_transport.routes for attempt in route.billing_attempts]

    propose_highlights(run_dir, call_model=gateway, count_tokens=load_token_counter(),
                       billing=billing, tokenizer=TOKENIZER_NAME)
    report("clipping")
    gateway = ModelGateway("clip_review", thinking="disabled")
    result = create_clips(video, renderer=renderer, call_model=gateway)
    return [
        {"name": Path(item["path"]).name, "title": item["title"],
         "start": item["start"], "end": item["end"], "duration": item["actual_duration"]}
        for item in result["clips"]
    ]


def create_app(
    *, runs_root: Path = PROJECT_ROOT / "runs", invite_codes: tuple[str, ...] | None = None,
    process: Callable[[Path, Report], list[dict]] = process_clip,
    video_process: Callable[..., list[dict]] = process_video,
    animation_process: Callable[..., list[dict]] = process_animation,
) -> FastAPI:
    root = runs_root.resolve()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        scan_skills()
        codes = invite_codes
        if codes is None:
            codes = tuple(code.strip() for code in os.environ.get("CLIP_INVITE_CODES", "").split(",") if code.strip())
        if not codes:
            raise RuntimeError("请在 .env 中设置 CLIP_INVITE_CODES")
        root.mkdir(parents=True, exist_ok=True)
        with (root / ".clip-service.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise RuntimeError("同一 runs 目录只允许启动一个切片服务进程") from None
            recover_interrupted(root)
            app.state.admission = Admission(root / ".clip-service-quota.sqlite3", codes)
            worker = app.state.worker = JobWorker()
            thread = Thread(target=worker.work, name="video-worker")
            thread.start()
            try:
                yield
            finally:
                worker.stop()
                await run_in_threadpool(thread.join)

    app = FastAPI(lifespan=lifespan)

    def lookup(run_id: str) -> tuple[Path, dict]:
        if not RUN_ID.fullmatch(run_id):
            raise HTTPException(404, "任务不存在")
        run_dir = root / run_id
        try:
            if run_dir.is_symlink():
                raise FileNotFoundError
            return run_dir, read_status(run_dir)
        except FileNotFoundError:
            raise HTTPException(404, "任务不存在") from None

    def new_run(invite: str, kind: str, upload: Path | None = None) -> Path:
        run_dir = root / f"web-{uuid4().hex}"
        with app.state.admission.reserve(invite):
            run_dir.mkdir()
            if upload is not None:
                upload.replace(run_dir / "source.video")
            write_run_record(run_dir / "submission.json", {"kind": kind, "owner": invite})
            set_status(run_dir, "queued")
        return run_dir

    @app.get("/", include_in_schema=False)
    async def page():
        return FileResponse(PROJECT_ROOT / "static" / "index.html")

    @app.post("/runs", status_code=202)
    async def submit(request: Request):
        admission = app.state.admission
        invite = admission.authorize_upload(request)
        admission.check_available(invite)
        with TemporaryDirectory(prefix=".clip-upload-", dir=root) as temp:
            upload = Path(temp) / "source.video"
            try:
                await save_upload(request, upload)
            except ClientDisconnect:
                raise HTTPException(400, "上传已中断") from None
            await run_in_threadpool(probe_upload, upload)
            run_dir = new_run(invite, "clip", upload)
            app.state.worker.queue.put((run_dir, process))
        return {"run_id": run_dir.name}

    async def submit_topic(request: Request, *, kind: str, handler: Callable[..., list[dict]]):
        admission = app.state.admission
        invite = admission.authorize(request)
        admission.check_available(invite)
        video = await read_video_request(request, animation=kind == "animation")
        if not os.environ.get("MINIMAX_API_KEY", "").strip():
            raise HTTPException(503, "服务器尚未配置 MiniMax，无法生成主题视频。")
        if kind == "animation" and os.environ.get("LLM_SUPPORTS_VISION", "").strip().lower() not in {"1", "true"}:
            raise HTTPException(503, "服务器尚未启用视觉模型，无法审片。")
        run_dir = new_run(invite, kind)
        app.state.worker.queue.put((run_dir, partial(handler, topic=video.topic, seconds=video.seconds)))
        return {"run_id": run_dir.name}

    @app.post("/videos", status_code=202)
    async def submit_video(request: Request):
        return await submit_topic(request, kind="video", handler=video_process)

    @app.post("/animations", status_code=202)
    async def submit_animation(request: Request):
        return await submit_topic(request, kind="animation", handler=animation_process)

    @app.get("/runs/{run_id}")
    async def get_run(run_id: str):
        return lookup(run_id)[1]

    def progress_cursor(run_id: str, request: Request) -> tuple[Path, int]:
        run_dir, _ = lookup(run_id)
        raw = request.headers.get("last-event-id")
        if raw is None:
            return run_dir, -1
        if not re.fullmatch(r"[0-9]{1,18}", raw):
            raise HTTPException(400, "Last-Event-ID 必须是非负整数")
        return run_dir, int(raw)

    @app.get("/runs/{run_id}/events", response_class=EventSourceResponse)
    async def events(cursor: Annotated[tuple[Path, int], Depends(progress_cursor)]) -> AsyncIterator[ServerSentEvent]:
        run_dir, last_seq = cursor
        while True:
            records = await run_in_threadpool(read_progress, run_dir)
            for record in records:
                if record["seq"] > last_seq:
                    yield ServerSentEvent(id=str(record["seq"]), data=record)
                    last_seq = record["seq"]
                if record["stage"] in TERMINAL:
                    return
            await sleep(0.5)

    @app.post("/runs/{run_id}/cancel", status_code=202)
    async def cancel(run_id: str, request: Request):
        invite = app.state.admission.authorize(request)
        run_dir, _ = lookup(run_id)
        if not compare_digest(invite, read_submission(run_dir).get("owner", "")):
            raise HTTPException(403, "只有提交任务的邀请码可以取消")
        return app.state.worker.cancel(run_dir)

    @app.get("/runs/{run_id}/video")
    async def get_video(run_id: str):
        run_dir, status = lookup(run_id)
        kind = read_submission(run_dir).get("kind")
        path = run_dir / ("knowledge-animation.mp4" if kind == "animation" else "final.mp4")
        if (
            status["stage"] != "done" or kind not in {"video", "animation"}
            or path.is_symlink() or not path.is_file()
        ):
            raise HTTPException(404, "成片不存在")
        return FileResponse(path, media_type="video/mp4", filename=path.name, content_disposition_type="inline")

    @app.get("/runs/{run_id}/clips/{name}")
    async def get_clip(run_id: str, name: str):
        run_dir, status = lookup(run_id)
        if (
            not CLIP_NAME.fullmatch(name)
            or status["stage"] != "done"
            or not any(clip["name"] == name for clip in status["clips"])
        ):
            raise HTTPException(404, "短片不存在")
        path = run_dir / "clips" / name
        if not path.is_file():
            raise HTTPException(404, "短片不存在")
        return FileResponse(path, media_type="video/mp4", filename=name, content_disposition_type="inline")

    return app


app = create_app()
