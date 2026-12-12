"""调用 MiniMax 同步 T2A 或提交、查询和下载异步语音任务。"""

import json
import re
import tarfile
from dataclasses import dataclass
from io import BytesIO
from pathlib import PurePosixPath
from typing import Literal, cast

from tools.minimax import Currency, MiniMaxClient, MiniMaxError, json_object, response_id

MODEL = "speech-2.8-turbo"
_RATE_LIMIT_DELAYS = (1.0, 2.0)
_EXPIRED_FILE = re.compile(
    r"(?:file|download (?:url|link)) (?:has |is )?expired|(?:文件|下载链接|链接)(?:已|已经)?过期",
    re.IGNORECASE,
)
_PROVIDER_CODES = {
    1000: "provider_error",
    1001: "timeout",
    1002: "rate_limited",
    1004: "authentication",
    1008: "insufficient_balance",
    1039: "rate_limited",
    1042: "invalid_characters",
    2013: "invalid_request",
    2049: "authentication",
}


def async_voice_payload(text: str, *, voice_id: str) -> dict:
    return {
        "model": MODEL,
        "text": text,
        "voice_setting": {"voice_id": voice_id},
        "audio_setting": {"format": "mp3"},
    }


def voice_payload(text: str, *, voice_id: str) -> dict:
    return dict(async_voice_payload(text, voice_id=voice_id), stream=False, output_format="hex")


@dataclass(frozen=True)
class VoiceSubmission:
    task_id: int
    trace_id: str | None
    usage_characters: int | None
    cost: float | None
    currency: Currency | None


VoiceStatus = Literal["processing", "success", "failed", "expired"]


@dataclass(frozen=True)
class VoiceQuery:
    status: VoiceStatus
    file_id: int | None = None


@dataclass(frozen=True)
class VoiceSubtitle:
    text: str
    start_ms: int
    end_ms: int


@dataclass(frozen=True)
class DownloadedVoice:
    content: bytes
    audio_length_ms: int | None
    subtitles: tuple[VoiceSubtitle, ...] = ()


def _numeric_id(value: object) -> int | None:
    if isinstance(value, str) and value.isascii() and value.isdecimal() and len(value) <= 20:
        value = int(value)
    return value if type(value) is int and value > 0 else None


@dataclass(frozen=True)
class VoiceMetadata:
    model: str
    trace_id: str | None
    audio_length_ms: int
    usage_characters: int | None
    cost: float | None
    currency: Currency | None
    subtitles: tuple[VoiceSubtitle, ...] = ()


@dataclass(frozen=True)
class GeneratedSpeech:
    content: bytes
    metadata: VoiceMetadata


class TTSToolError(MiniMaxError):
    """MiniMax 配音调用失败。"""

    retryable_provider_codes = frozenset({1002, 1039})


class VoiceTaskError(TTSToolError):
    """任务已存在或结果未知，不能释放提交时保留的付费名额。"""

    retryable_provider_codes = frozenset()


class MiniMaxTTSTool(MiniMaxClient):
    error_type = TTSToolError
    provider_codes = _PROVIDER_CODES

    @property
    def endpoint(self) -> str:
        return self._base_url

    @staticmethod
    def _validate_input(text: str, voice_id: str) -> None:
        if not text.strip() or len(text) >= 10_000 or not voice_id.strip():
            raise TTSToolError(code="invalid_request")

    def submit(self, text: str, *, voice_id: str) -> VoiceSubmission:
        self._validate_input(text, voice_id)
        body = self._request_with_retry(
            "/v1/t2a_async_v2", async_voice_payload(text, voice_id=voice_id), delays=_RATE_LIMIT_DELAYS,
        )
        task_id = _numeric_id(body.get("task_id"))
        trace_id = response_id(body, self.trace_field)
        if task_id is None:
            raise TTSToolError(code="invalid_response", trace_id=trace_id)
        usage = body.get("usage_characters")
        if type(usage) is not int or usage < 0:
            usage = None
        cost, currency = self._estimate_cost(MODEL, units=usage, units_per_price=10_000)
        return VoiceSubmission(task_id, trace_id, usage, cost, currency)

    def query(self, task_id: int) -> VoiceQuery:
        response = self._send("GET", "/v1/query/t2a_async_query_v2", params={"task_id": task_id})
        body = self._check_response(response)
        status = body.get("status")
        status = status.strip().lower() if isinstance(status, str) else None
        file_id = _numeric_id(body.get("file_id"))
        returned_task_id = body.get("task_id")
        if ((returned_task_id is not None and _numeric_id(returned_task_id) != task_id)
                or status not in ("processing", "success", "failed", "expired")
                or (status == "success" and file_id is None)):
            raise TTSToolError(code="invalid_response")
        return VoiceQuery(cast(VoiceStatus, status), file_id if status == "success" else None)

    def download(self, file_id: int) -> DownloadedVoice:
        response = self._send("GET", "/v1/files/retrieve_content", params={"file_id": file_id})
        if response.status_code in (404, 410):
            raise TTSToolError(code="voice_task_expired", http_status=response.status_code)
        is_json = response.content.lstrip().startswith(b"{")
        if is_json and response.is_success:
            try:
                body = json_object(response.json())
            except ValueError:
                body = {}
            message = json_object(body.get("base_resp")).get("status_msg")
            if isinstance(message, str) and _EXPIRED_FILE.fullmatch(message.strip().rstrip(".。")):
                raise TTSToolError(code="voice_task_expired", http_status=response.status_code)
        if not response.is_success or is_json:
            self._check_response(response)
            raise TTSToolError(code="invalid_response")
        return _read_voice_archive(response.content)

    def synthesize(self, text: str, *, voice_id: str) -> GeneratedSpeech:
        self._validate_input(text, voice_id)
        body = self._request_with_retry(
            "/v1/t2a_v2",
            voice_payload(text, voice_id=voice_id),
            delays=_RATE_LIMIT_DELAYS,
        )
        trace_id = response_id(body, self.trace_field)
        data = json_object(body.get("data"))
        status = data.get("status")
        audio_hex = data.get("audio")
        if type(status) is not int or status != 2 or not isinstance(audio_hex, str):
            raise TTSToolError(code="invalid_response", trace_id=trace_id)
        try:
            content = bytes.fromhex(audio_hex)
        except ValueError:
            raise TTSToolError(code="invalid_response", trace_id=trace_id) from None

        extra = json_object(body.get("extra_info"))
        length_ms = extra.get("audio_length")
        if not content or type(length_ms) is not int or length_ms <= 0:
            raise TTSToolError(code="invalid_response", trace_id=trace_id)

        # 中文计费字符数已由 MiniMax 计算，直接用响应值。
        usage_characters = extra.get("usage_characters")
        if type(usage_characters) is not int or usage_characters < 0:
            usage_characters = None
        cost, currency = self._estimate_cost(MODEL, units=usage_characters, units_per_price=10_000)
        return GeneratedSpeech(
            content=content,
            metadata=VoiceMetadata(
                model=MODEL,
                trace_id=trace_id,
                audio_length_ms=length_ms,
                usage_characters=usage_characters,
                cost=cost,
                currency=currency,
            ),
        )


def _read_subtitles(body: object) -> tuple[VoiceSubtitle, ...]:
    if not isinstance(body, list):
        return ()
    subtitles = []
    previous_end = 0
    for value in body:
        item = json_object(value)
        text, start, end = item.get("text"), item.get("time_begin"), item.get("time_end")
        if (not isinstance(text, str) or not text.strip() or type(start) not in (int, float)
                or type(end) not in (int, float) or not previous_end <= start < end <= 86_400_000):
            return ()
        subtitle = VoiceSubtitle(text.strip(), round(start), round(end))
        if subtitle.start_ms >= subtitle.end_ms:
            return ()
        subtitles.append(subtitle)
        previous_end = end
    return tuple(subtitles)


def _read_voice_archive(content: bytes) -> DownloadedVoice:
    if len(content) > 32 * 1024 * 1024:
        raise TTSToolError(code="invalid_response")
    try:
        with tarfile.open(fileobj=BytesIO(content), mode="r:") as archive:
            audio = None
            audio_name = None
            lengths = {}
            subtitles = {}
            for member in archive:
                name = PurePosixPath(member.name)
                if not member.isfile():
                    continue
                # 仅读取文件内容。归档里的路径不参与本地写入。
                if name.suffix == ".mp3":
                    if audio is not None or not 0 < member.size <= len(content):
                        raise TTSToolError(code="invalid_response")
                    with archive.extractfile(member) as source:
                        audio = source.read()
                    audio_name = name
                elif name.suffix == ".extra" and 0 < member.size <= 64 * 1024:
                    with archive.extractfile(member) as source:
                        try:
                            length = json_object(json.load(source)).get("audio_length")
                        except ValueError:
                            length = None
                    if type(length) is int and length > 0:
                        lengths[name] = length
                elif name.suffix == ".titles" and 0 < member.size <= 512 * 1024:
                    with archive.extractfile(member) as source:
                        try:
                            cues = _read_subtitles(json.load(source))
                        except ValueError:
                            cues = ()
                    if cues:
                        subtitles[name] = cues
    except (tarfile.TarError, OSError, EOFError):
        raise TTSToolError(code="invalid_response") from None
    if not audio or not (audio.startswith(b"ID3") or (audio[0] == 255 and len(audio) > 1 and audio[1] & 224 == 224)):
        raise TTSToolError(code="invalid_response")
    assert audio_name is not None
    return DownloadedVoice(audio, lengths.get(audio_name.with_suffix(".extra")),
                           subtitles.get(audio_name.with_suffix(".titles"), ()))
