"""定义审片签字和由代码收集的逐镜证据。"""

from collections import Counter
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from schemas import Storyboard

Sha256 = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class ContractModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True, allow_inf_nan=False)


class ShotSignoff(ContractModel):
    shot: int = Field(ge=1)
    ok: bool
    note: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]


class PassDecision(ContractModel):
    verdict: Literal["pass"]
    shots: list[ShotSignoff]


class ShotEvidence(ContractModel):
    shot: int = Field(ge=1)
    image_sha256: Sha256 | None
    audio_sha256: Sha256 | None
    audio_seconds: Annotated[float, Field(gt=0)] | None
    narration_sha256: Sha256
    narration_matches_record: bool


def verify(storyboard: Storyboard, evidence: dict[int, ShotEvidence], decision: PassDecision) -> list[str]:
    issues = []
    shots = {shot.shot for shot in storyboard.shots}
    signatures = Counter(signoff.shot for signoff in decision.shots)
    for shot in sorted(signatures.keys() - shots):
        issues.append(f"第 {shot} 镜不在当前分镜中")
    for signoff in decision.shots:
        if not signoff.ok:
            issues.append(f"第 {signoff.shot} 镜尚未签字通过（ok:false）")
    for shot in sorted(shots):
        if signatures[shot] == 0:
            issues.append(f"第 {shot} 镜签字缺失")
        elif signatures[shot] > 1:
            issues.append(f"第 {shot} 镜签字重复")
        item = evidence.get(shot)
        if item is None or item.image_sha256 is None:
            issues.append(f"第 {shot} 镜缺图片或图片无法读取")
        if item is None or item.audio_sha256 is None:
            issues.append(f"第 {shot} 镜缺配音")
        elif item.audio_seconds is None:
            issues.append(f"第 {shot} 镜缺有效的实测配音时长")
        if item is not None and not item.narration_matches_record:
            issues.append(f"第 {shot} 镜配音记录与当前旁白不符")
    return issues
