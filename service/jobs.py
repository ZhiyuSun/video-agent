"""串行任务的状态、取消标记和可重放的阶段记录。"""

import json
import logging
import re
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from queue import Queue
from threading import Lock

from runtime.redaction import run_redactor
from toolkit.artifacts import write_run_record

RUN_ID = re.compile(r"web-[0-9a-f]{32}")
TERMINAL = {"done", "failed", "cancelled"}
Report = Callable[[str], None]
Process = Callable[[Path, Report], list[dict]]
logger = logging.getLogger(__name__)


def read_status(run_dir: Path) -> dict:
    return json.loads((run_dir / "status.json").read_bytes())


def read_submission(run_dir: Path) -> dict:
    path = run_dir / "submission.json"
    try:
        return json.loads(path.read_bytes())
    except FileNotFoundError:
        return {}  # 旧切片任务没有提交记录。


def read_progress(run_dir: Path) -> list[dict]:
    path = run_dir / "progress.jsonl"
    try:
        content = path.read_bytes()
    except FileNotFoundError:
        return []
    return [json.loads(line) for line in content.split(b"\n")[:-1]]


def append_progress(run_dir: Path, status: dict) -> None:
    path = run_dir / "progress.jsonl"
    with path.open("a+b") as stream:
        stream.seek(0)
        content = stream.read()
        end = content.rfind(b"\n") + 1
        if end < len(content):
            stream.truncate(end)  # 上次进程可能在写完一行前退出。
        previous = content[:end].splitlines()
        seq = json.loads(previous[-1])["seq"] + 1 if previous else 0
        event = {
            "seq": seq, "stage": status["stage"], "ts": datetime.now(timezone.utc).isoformat(),
            "kind": read_submission(run_dir).get("kind", "clip"), "error": status["error"],
        }
        stream.write((json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8"))
        stream.flush()


def set_status(run_dir: Path, stage: str, *, error: str | None = None, clips: list[dict] | None = None) -> None:
    status = {"run_id": run_dir.name, "stage": stage, "error": error, "clips": [] if clips is None else clips}
    # 终态事件一旦可见，查询接口必须已经能读到完整快照。
    write_run_record(run_dir / "status.json", status)
    append_progress(run_dir, status)


def recover_interrupted(root: Path) -> None:
    for run_dir in root.iterdir():
        if not RUN_ID.fullmatch(run_dir.name) or not run_dir.is_dir() or run_dir.is_symlink():
            continue
        try:
            status = read_status(run_dir)
        except FileNotFoundError:
            continue
        records = read_progress(run_dir)
        if not records or records[-1]["stage"] != status["stage"]:
            append_progress(run_dir, status)
        if status["stage"] not in TERMINAL:
            set_status(run_dir, "failed", error="服务重启，任务已中断。请重新提交。")


class JobCancelled(Exception):
    pass


class JobFailed(Exception):
    """可安全显示给网页用户的业务失败。"""


class JobWorker:
    def __init__(self) -> None:
        self.queue: Queue[tuple[Path, Process] | None] = Queue()
        self._lock = Lock()
        self._stopping = False
        self._current: Path | None = None
        self._cancel_requested = False

    def stop(self) -> None:
        with self._lock:
            self._stopping = True
            self.queue.put(None)

    def cancel(self, run_dir: Path) -> dict:
        with self._lock:
            stage = read_status(run_dir)["stage"]
            if stage in TERMINAL:
                return {"stage": stage, "cancel_requested": False}
            if self._current == run_dir:
                self._cancel_requested = True
                return {"stage": stage, "cancel_requested": True}
            set_status(run_dir, "cancelled")
            return {"stage": "cancelled", "cancel_requested": False}

    def work(self) -> None:
        while (job := self.queue.get()) is not None:
            run_dir, process = job
            with self._lock:
                if self._stopping:
                    return
                if read_status(run_dir)["stage"] in TERMINAL:
                    continue
                self._current = run_dir
                self._cancel_requested = False
            self._run(run_dir, process)

    def _run(self, run_dir: Path, process: Process) -> None:
        stage = "queued"

        def report(next_stage: str) -> None:
            nonlocal stage
            with self._lock:
                if self._cancel_requested:
                    raise JobCancelled
                set_status(run_dir, next_stage)
                stage = next_stage

        result = []
        error = None
        try:
            result = process(run_dir, report)
        except JobCancelled:
            pass
        except JobFailed as exc:
            error = str(exc)
        except Exception as exc:
            logger.error("%s %s: %s", run_dir.name, stage, run_redactor()(str(exc)))
            error = f"{stage} 阶段处理失败（{type(exc).__name__}）"
        with self._lock:
            if self._cancel_requested:
                set_status(run_dir, "cancelled")
            elif error is not None:
                set_status(run_dir, "failed", error=error)
            else:
                set_status(run_dir, "done", clips=result)
            self._current = None
