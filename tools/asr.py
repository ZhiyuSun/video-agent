"""用本地 faster-whisper 流式产出带时间坐标的转写片段。"""

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
import wave

from toolkit.cache import CACHE_ROOT


_SENTENCE_ENDINGS = tuple("。！？；.!?;")


@dataclass(frozen=True)
class SpeechSpan:
    start: float
    end: float
    text: str


def transcribe_local(audio: Path, *, model: str, language: str) -> Iterator[SpeechSpan]:
    try:
        import numpy as np
        from faster_whisper import WhisperModel
    except ImportError as exc:
        raise RuntimeError("请先安装 requirements-asr.txt 中的本地转写依赖") from exc

    whisper = WhisperModel(model, device="cpu", compute_type="int8", download_root=str(CACHE_ROOT / "asr-models"))
    # FFmpeg 已输出 16 kHz PCM。直接交给 Whisper 样本，避免用 PyAV 重复解码和重采样。
    with wave.open(str(audio), "rb") as stream:
        if (stream.getframerate(), stream.getnchannels(), stream.getsampwidth()) != (16000, 1, 2):
            raise ValueError("ASR 需要 16 kHz 单声道 16 位 PCM 音频")
        samples = np.frombuffer(stream.readframes(stream.getnframes()), dtype="<i2").astype(np.float32) / 32768
    segments, _ = whisper.transcribe(samples, language=language, vad_filter=True, word_timestamps=True, beam_size=1)
    for segment in segments:
        if not segment.words:
            yield SpeechSpan(segment.start, segment.end, segment.text)
            continue
        words = []
        for word in segment.words:
            words.append(word)
            if word.word.rstrip().rstrip("”’\"'）)」』").endswith(_SENTENCE_ENDINGS):
                yield SpeechSpan(words[0].start, words[-1].end, "".join(item.word for item in words))
                words.clear()
        if words:
            yield SpeechSpan(words[0].start, words[-1].end, "".join(item.word for item in words))
