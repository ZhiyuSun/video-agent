"""收集审片证据并校验它绑定的本地产物。"""

import base64
import hashlib
from io import BytesIO
from pathlib import Path

from PIL import Image
from pydantic import Field, model_validator

from agent.completion import ContractModel, Sha256, ShotEvidence
from pipeline.artifacts import read_storyboard
from schemas import Storyboard
from toolkit.artifacts import read_shot_manifest
from tools.ffmpeg import FFmpeg, FFmpegError, resolve_run_path

REVIEWED_STORYBOARD = "storyboard.reviewed.json"
COMPLETION_FILE = "completion.json"
_IMAGE_LONG_EDGE = 512


class CompletionRecord(ContractModel):
    review_id: str
    storyboard_sha256: Sha256
    shots: list[ShotEvidence] = Field(min_length=1)
    final_sha256: Sha256

    @model_validator(mode="after")
    def require_complete_shots(self) -> "CompletionRecord":
        for number, item in enumerate(self.shots, start=1):
            if (item.shot != number or item.image_sha256 is None or item.audio_sha256 is None
                    or item.audio_seconds is None or not item.narration_matches_record):
                raise ValueError("镜头证据缺失或顺序无效")
        return self


def _digest(content: bytes) -> str:
    return hashlib.sha256(content).hexdigest()


def storyboard_sha256(storyboard: Storyboard) -> str:
    return _digest(storyboard.model_dump_json(exclude_unset=True).encode("utf-8"))


def file_sha256(path: Path) -> str | None:
    try:
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()
    except FileNotFoundError:
        return None


def _image_evidence(path: Path) -> tuple[str | None, str | None]:
    try:
        original = path.read_bytes()
        with Image.open(BytesIO(original)) as source:
            source.thumbnail((_IMAGE_LONG_EDGE, _IMAGE_LONG_EDGE), Image.Resampling.LANCZOS)
            with source.convert("RGB") as image, BytesIO() as output:
                image.info.clear()
                image.save(output, format="PNG")
                encoded = base64.b64encode(output.getvalue()).decode("ascii")
    except (OSError, Image.DecompressionBombError):
        return None, None
    return _digest(original), f"data:image/png;base64,{encoded}"


def collect_evidence(storyboard: Storyboard, renderer: FFmpeg) -> tuple[dict[int, ShotEvidence], dict[int, str]]:
    evidence = {}
    image_urls = {}
    run_dir = renderer.run_dir
    recorded_narrations = {
        row["shot"]: row["narration"]
        for row in read_shot_manifest(renderer.path_in_run(run_dir / "voice.json"))
        if row["status"] in {"success", "cached"}
    }
    for shot in storyboard.shots:
        name = f"shot_{shot.shot:02d}"
        image = renderer.path_in_run(run_dir / "images" / f"{name}.png")
        audio = renderer.path_in_run(run_dir / "audio" / f"{name}.mp3")
        image_hash, url = _image_evidence(image)
        if url is not None:
            image_urls[shot.shot] = url
        audio_hash = file_sha256(audio)
        seconds = None
        if audio_hash is not None:
            try:
                info = renderer.probe(audio)
            except FFmpegError:
                pass
            else:
                if info.has_audio:
                    seconds = float(info.duration)
        evidence[shot.shot] = ShotEvidence(
            shot=shot.shot, image_sha256=image_hash, audio_sha256=audio_hash,
            audio_seconds=seconds, narration_sha256=_digest(shot.narration.encode("utf-8")),
            narration_matches_record=recorded_narrations.get(shot.shot, shot.narration) == shot.narration,
        )
    return evidence, image_urls


def evidence_changes(run_dir: Path, record: CompletionRecord) -> list[str]:
    issues = []
    resolve_run_path(run_dir, run_dir / REVIEWED_STORYBOARD)
    try:
        storyboard = read_storyboard(run_dir, filename=REVIEWED_STORYBOARD)
    except (FileNotFoundError, ValueError):
        issues.append("审片分镜缺失或无效")
        narrations = None
    else:
        if len(storyboard.shots) != len(record.shots) or storyboard_sha256(storyboard) != record.storyboard_sha256:
            issues.append("审片分镜已变更")
        narrations = {shot.shot: _digest(shot.narration.encode("utf-8")) for shot in storyboard.shots}
    for item in record.shots:
        name = f"shot_{item.shot:02d}"
        for label, relative, expected in (
            ("图片", f"images/{name}.png", item.image_sha256),
            ("配音", f"audio/{name}.mp3", item.audio_sha256),
        ):
            actual = file_sha256(resolve_run_path(run_dir, run_dir / relative))
            if actual is None or actual != expected:
                issues.append(f"第 {item.shot} 镜{label}已变更或缺失")
        if narrations is not None and narrations.get(item.shot) != item.narration_sha256:
            issues.append(f"第 {item.shot} 镜旁白已变更或缺失")
    final = resolve_run_path(run_dir, run_dir / "final.mp4")
    if file_sha256(final) != record.final_sha256:
        issues.append("成片 final.mp4 已变更或缺失")
    return issues


def check_completion(run_dir: Path) -> list[str]:
    run_dir = run_dir.resolve(strict=True)
    path = resolve_run_path(run_dir, run_dir / COMPLETION_FILE)
    try:
        record = CompletionRecord.model_validate_json(path.read_bytes())
    except FileNotFoundError:
        return ["缺少 completion.json"]
    except ValueError:
        return ["completion.json 格式无效"]
    return evidence_changes(run_dir, record)
