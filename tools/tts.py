"""调用 MiniMax 同步 T2A，返回 MP3 字节和服务端报告的时长。"""

from dataclasses import dataclass

from tools.minimax import Currency, MiniMaxClient, MiniMaxError, json_object, response_id

MODEL = "speech-2.8-turbo"
_RATE_LIMIT_DELAYS = (1.0, 2.0)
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


def voice_payload(text: str, *, voice_id: str) -> dict:
    return {
        "model": MODEL,
        "text": text,
        "stream": False,
        "output_format": "hex",
        "voice_setting": {"voice_id": voice_id},
        "audio_setting": {"format": "mp3"},
    }


@dataclass(frozen=True)
class VoiceMetadata:
    model: str
    trace_id: str | None
    audio_length_ms: int
    usage_characters: int | None
    cost: float | None
    currency: Currency | None


@dataclass(frozen=True)
class GeneratedSpeech:
    content: bytes
    metadata: VoiceMetadata


class TTSToolError(MiniMaxError):
    """同步语音合成失败。"""

    retryable_provider_codes = frozenset({1002, 1039})


class MiniMaxTTSTool(MiniMaxClient):
    error_type = TTSToolError
    provider_codes = _PROVIDER_CODES

    def synthesize(self, text: str, *, voice_id: str) -> GeneratedSpeech:
        if not text.strip() or len(text) >= 10_000 or not voice_id.strip():
            raise TTSToolError(code="invalid_request")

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
