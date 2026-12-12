"""在工具运行时的审计锁内保存和恢复每镜 MiniMax 配音任务。"""

from collections.abc import Callable
from dataclasses import asdict
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from typing import Literal

from pydantic import BaseModel, ConfigDict, TypeAdapter

from toolkit.artifacts import write_run_record
from toolkit.cache import cache_key
from toolkit.definition import ExecutionContext
from tools.ffmpeg import FFmpeg, FFmpegError
from tools.minimax import Currency
from tools.tts import MODEL, GeneratedSpeech, TTSToolError, VoiceMetadata, VoiceTaskError, async_voice_payload

_POLL_SECONDS = 2.0
_POLL_BUDGET = 180.0
_REJECTED_SUBMISSION = frozenset({
    "config_missing", "config_invalid", "authentication", "insufficient_balance",
    "invalid_request", "invalid_characters", "rate_limited",
})


class VoiceTask(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    status: Literal["submitting", "submitted", "succeeded", "failed", "unknown"]
    payload_sha256: str
    endpoint_sha256: str
    started_at: str
    task_id: int | None = None
    file_id: int | None = None
    trace_id: str | None = None
    usage_characters: int | None = None
    cost: float | None = None
    currency: Currency | None = None
    error_code: str | None = None
    audio_sha256: str | None = None
    audio_length_ms: int | None = None


_LEDGER = TypeAdapter(dict[str, list[VoiceTask]])
_Publish = Callable[[GeneratedSpeech], dict[str, object]]


def _read_voice_tasks(path: Path) -> dict[str, list[VoiceTask]]:
    try:
        return _LEDGER.validate_json(path.read_bytes())
    except FileNotFoundError:
        return {}


def latest_voice_tasks(ctx: ExecutionContext) -> dict[int, VoiceTask]:
    return {int(shot): tasks[-1] for shot, tasks in _read_voice_tasks(ctx.path("voice_tasks.json")).items() if tasks}


class VoiceTasks:
    def __init__(self, ctx: ExecutionContext, *, shot: int, text: str, voice_id: str) -> None:
        self.ctx = ctx
        self.shot = str(shot)
        self.text = text
        self.voice_id = voice_id
        self.client = ctx.voice_client
        self.payload = async_voice_payload(text, voice_id=voice_id)
        self.payload_hash = cache_key(self.payload)
        self.path = ctx.path("voice_tasks.json")
        self.relative_audio = f"audio/shot_{shot:02d}.mp3"
        self.audio = ctx.path(self.relative_audio)
        self.endpoint_hash = sha256(self.client.endpoint.encode()).hexdigest() if self.client else None
        self.records = _read_voice_tasks(self.path)
        self.attempts = self.records.setdefault(self.shot, [])

    def _save(self) -> None:
        write_run_record(self.path, {shot: [task.model_dump() for task in tasks] for shot, tasks in self.records.items()})

    def _update(self, **changes) -> VoiceTask:
        task = self.attempts[-1].model_copy(update=changes)
        self.attempts[-1] = task
        self._save()
        return task

    def _progress(self, action: str, task_id: int | None = None) -> None:
        suffix = f" task_id={task_id}" if task_id is not None else ""
        self.ctx.voice_progress(f"第 {self.shot} 镜 {action}{suffix}")

    def prepare(self, publish: _Publish) -> Callable[[], dict[str, object]] | None:
        if self.ctx.voice_resume_task_id is not None:
            # 恢复只允许查询匹配的任务。预检与执行之间任务可能已经变更。
            if self.attempts:
                task = self.attempts[-1]
                if (task.task_id == self.ctx.voice_resume_task_id
                        and task.status in ("submitted", "succeeded") and task.payload_sha256 == self.payload_hash):
                    return lambda: self._resume(task, publish)
            return self._report_mismatch
        if not self.attempts:
            return None
        task = self.attempts[-1]
        if task.status == "submitting":
            task = self._update(status="unknown", error_code="voice_task_unknown")
        matching_input = task.payload_sha256 == self.payload_hash
        if task.status == "unknown":
            if self.ctx.resubmit_unknown and matching_input and task.endpoint_sha256 == self.endpoint_hash:
                return None
            return self._report_unknown
        if task.status == "failed":
            if matching_input and task.error_code == "voice_task_failed":
                return lambda: self._report_failed(task)
            return None
        if not matching_input and task.status == "succeeded":
            return None  # 新旁白是新的生成请求
        if not matching_input:
            return self._report_mismatch
        return lambda: self._resume(task, publish)

    def _report_unknown(self) -> dict[str, object]:
        self._progress("提交结果未知。核实账单后可用 --resubmit-unknown 明确允许重提")
        raise VoiceTaskError(code="voice_task_unknown")

    def _report_mismatch(self) -> dict[str, object]:
        self._progress("配音请求与台账不符，请恢复提交时的分镜和 MiniMax 站点")
        raise VoiceTaskError(code="voice_task_mismatch")

    def _report_failed(self, task: VoiceTask) -> dict[str, object]:
        self._progress("远端配音失败", task.task_id)
        raise VoiceTaskError(code="voice_task_failed")

    def submit(self, publish: _Publish) -> dict[str, object]:
        client = self.client
        if client is None or self.endpoint_hash is None:
            raise TTSToolError(code="config_missing")
        self.attempts.append(VoiceTask(
            status="submitting", payload_sha256=self.payload_hash, endpoint_sha256=self.endpoint_hash,
            started_at=datetime.now(UTC).isoformat(),
        ))
        self._save()
        try:
            ticket = client.submit(self.text, voice_id=self.voice_id)
        except TTSToolError as exc:
            state = "failed" if exc.code in _REJECTED_SUBMISSION else "unknown"
            self._update(status=state, error_code=exc.code)
            if state == "unknown":
                self._progress("提交结果未知。核实账单后可用 --resubmit-unknown 明确允许重提")
            raise
        # 在输出进度、查询任务或下载之前，先发布服务商任务号。
        task = self._update(status="submitted", **asdict(ticket))
        self._progress("已提交配音", task.task_id)
        return self._collect(task, publish)

    def _resume(self, task: VoiceTask, publish: _Publish) -> dict[str, object]:
        if task.status == "succeeded" and task.audio_sha256 and task.audio_length_ms:
            try:
                valid = sha256(self.audio.read_bytes()).hexdigest() == task.audio_sha256
            except FileNotFoundError:
                valid = False
            if valid:
                return {
                    "path": self.relative_audio, "duration_seconds": task.audio_length_ms / 1000,
                    "cost": 0.0, "currency": task.currency, "cached": True,
                }
        if self.endpoint_hash is not None and task.endpoint_sha256 != self.endpoint_hash:
            return self._report_mismatch()
        self._progress("恢复查询配音", task.task_id)
        return self._collect(task, publish)

    def _collect(self, task: VoiceTask, publish: _Publish) -> dict[str, object]:
        client = self.client
        if client is None or task.task_id is None:
            raise VoiceTaskError(code="config_missing" if client is None else "invalid_response")
        deadline = monotonic() + _POLL_BUDGET
        try:
            while True:
                result = client.query(task.task_id)
                if result.status != "processing":
                    break
                if monotonic() + _POLL_SECONDS >= deadline:
                    raise TTSToolError(code="timeout")
                sleep(_POLL_SECONDS)

            if result.status == "expired":
                raise TTSToolError(code="voice_task_expired")
            if result.status == "failed":
                raise TTSToolError(code="voice_task_failed")
            assert result.file_id is not None
            task = self._update(file_id=result.file_id)
            download = client.download(result.file_id)
            audio = download.content
            length = download.audio_length_ms or _audio_length_ms(self.ctx.run_dir, audio)
        except TTSToolError as exc:
            if exc.code in ("voice_task_expired", "voice_task_failed"):
                self._update(status="failed", error_code=exc.code)
                self._progress("远端产物已过期，需要重新提交" if exc.code == "voice_task_expired" else "远端配音失败", task.task_id)
            raise VoiceTaskError(
                code=exc.code, provider_code=exc.provider_code, http_status=exc.http_status, trace_id=exc.trace_id,
            ) from None

        metadata = VoiceMetadata(MODEL, task.trace_id, length, task.usage_characters, task.cost, task.currency,
                                 download.subtitles)
        output = publish(GeneratedSpeech(audio, metadata))
        self._update(status="succeeded", audio_sha256=sha256(audio).hexdigest(), audio_length_ms=length)
        self._progress("配音已下载", task.task_id)
        return output


def _audio_length_ms(run_dir: Path, content: bytes) -> int:
    # ffprobe 只读本地 MP3，不解析供应商返回的任何命令或路径。
    with TemporaryDirectory(dir=run_dir) as temporary:
        audio = Path(temporary) / "voice.mp3"
        audio.write_bytes(content)
        try:
            info = FFmpeg(run_dir).probe(audio)
        except FFmpegError:
            raise TTSToolError(code="invalid_response") from None
    length = round(info.duration * 1000)
    if not info.has_audio or info.has_video or length <= 0:
        raise TTSToolError(code="invalid_response")
    return length
