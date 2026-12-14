"""本地切片服务。HTTP 请求只做准入，单独的 worker 串行处理已接收的任务。"""

import fcntl
import json
import logging
import os
import re
from collections.abc import Callable
from contextlib import asynccontextmanager
from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory
from threading import Event, Thread
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from starlette.concurrency import run_in_threadpool
from starlette.requests import ClientDisconnect

from pipeline.clips import create_clips
from pipeline.highlights import propose_highlights
from pipeline.transcript import transcribe_run
from runtime.gateway import ModelGateway
from runtime.redaction import run_redactor
from runtime.token_count import TOKENIZER_NAME, load_token_counter
from toolkit.artifacts import write_run_record
from tools.ffmpeg import FFmpeg

from .admission import UPLOAD_FORMATS, Admission, probe_upload, save_upload

PROJECT_ROOT = Path(__file__).resolve().parents[1]
RUN_ID = re.compile(r"web-[0-9a-f]{32}")
CLIP_NAME = re.compile(r"clip_\d{2}\.mp4")
ACTIVE = {"queued", "transcribing", "highlighting", "clipping"}
logger = logging.getLogger(__name__)
Report = Callable[[str], None]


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


def set_status(run_dir: Path, stage: str, *, error: str | None = None, clips: list[dict] | None = None) -> None:
    write_run_record(run_dir / "status.json", {
        "run_id": run_dir.name, "stage": stage, "error": error, "clips": [] if clips is None else clips,
    })


def recover_interrupted(root: Path) -> None:
    for run_dir in root.iterdir():
        if not RUN_ID.fullmatch(run_dir.name) or not run_dir.is_dir() or run_dir.is_symlink():
            continue
        try:
            status = json.loads((run_dir / "status.json").read_bytes())
        except FileNotFoundError:
            continue
        if status["stage"] in ACTIVE:
            set_status(run_dir, "failed", error="服务重启，任务已中断。请重新上传。")


def work(queue: Queue[Path | None], stop: Event, process: Callable[[Path, Report], list[dict]]) -> None:
    while not stop.is_set():
        run_dir = queue.get()
        if run_dir is None or stop.is_set():
            return
        stage = "queued"

        def report(next_stage: str) -> None:
            nonlocal stage
            stage = next_stage
            set_status(run_dir, stage)

        try:
            set_status(run_dir, "done", clips=process(run_dir, report))
        except Exception as exc:
            logger.error("%s %s: %s", run_dir.name, stage, run_redactor()(str(exc)))
            set_status(run_dir, "failed", error=f"{stage} 阶段处理失败（{type(exc).__name__}）")


def create_app(
    *, runs_root: Path = PROJECT_ROOT / "runs", invite_codes: tuple[str, ...] | None = None,
    process: Callable[[Path, Report], list[dict]] = process_clip,
) -> FastAPI:
    root = runs_root.resolve()

    @asynccontextmanager
    async def lifespan(app: FastAPI):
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
            queue: Queue[Path | None] = Queue()
            stop = Event()
            app.state.queue = queue
            thread = Thread(target=work, args=(queue, stop, process), name="clip-worker")
            thread.start()
            try:
                yield
            finally:
                stop.set()
                queue.put(None)
                await run_in_threadpool(thread.join)

    app = FastAPI(lifespan=lifespan)

    def lookup(run_id: str) -> tuple[Path, dict]:
        if not RUN_ID.fullmatch(run_id):
            raise HTTPException(404, "任务不存在")
        run_dir = root / run_id
        try:
            return run_dir, json.loads((run_dir / "status.json").read_bytes())
        except FileNotFoundError:
            raise HTTPException(404, "任务不存在") from None

    @app.get("/", include_in_schema=False)
    async def page():
        return FileResponse(PROJECT_ROOT / "static" / "index.html")

    @app.post("/runs", status_code=202)
    async def submit(request: Request):
        admission = app.state.admission
        invite = admission.authorize(request)
        admission.check_available(invite)
        with TemporaryDirectory(prefix=".clip-upload-", dir=root) as temp:
            upload = Path(temp) / "source.video"
            try:
                await save_upload(request, upload)
            except ClientDisconnect:
                raise HTTPException(400, "上传已中断") from None
            await run_in_threadpool(probe_upload, upload)
            with admission.reserve(invite):
                run_dir = root / f"web-{uuid4().hex}"
                run_dir.mkdir()
                upload.replace(run_dir / upload.name)
                set_status(run_dir, "queued")
            app.state.queue.put(run_dir)
        return {"run_id": run_dir.name}

    @app.get("/runs/{run_id}")
    async def get_run(run_id: str):
        return lookup(run_id)[1]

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
