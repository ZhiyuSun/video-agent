"""重复运行真实的分镜生成路径，汇总业务校验和旁白填充率。"""

import argparse
import json
import sys
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter

from llm_types import ModelCallErrorCode
from runtime.pricing import CostBreakdown, CostTotal
from runtime.storyboard_run import RunStatus, StoryboardRun, run_storyboard
from schemas import max_narration_chars


_BATCH_ABORT_CODES: frozenset[ModelCallErrorCode] = frozenset({
    "config_missing", "config_invalid", "authentication", "insufficient_balance",
})


class EvalAborted(RuntimeError):
    """模型配置或账户问题需要人工处理，剩余试验无法继续。"""


class EvalCase(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    id: str = Field(min_length=1)
    topic: str = Field(min_length=1)
    seconds: int = Field(gt=0)
    min_narration_fill: float = Field(gt=0, le=1)


@dataclass(frozen=True)
class NarrationFillCheck:
    narration_chars: int
    max_chars: int
    fill_ratio: float
    min_ratio: float
    passed: bool


@dataclass(frozen=True)
class Trial:
    case_id: str
    trial: int
    run_dir: str
    status: RunStatus
    repair_rounds: int
    round_error_codes: list[list[str]]
    narration_fill: NarrationFillCheck | None
    model: str | None
    prompt_version: str
    prompt_fingerprint: str
    served_model: str | None
    round_served_models: list[str | None]
    cost: CostBreakdown

    @property
    def outcome(self) -> Literal["passed", "failed", "execution_failed"]:
        if self.status in {"model_call_failed", "timeout"}:
            return "execution_failed"
        if self.status == "success" and self.narration_fill is not None and self.narration_fill.passed:
            return "passed"
        return "failed"


def load_cases() -> list[EvalCase]:
    path = Path(__file__).with_name("cases.json")
    cases = TypeAdapter(list[EvalCase]).validate_json(path.read_text(encoding="utf-8"))
    if not cases or len({case.id for case in cases}) != len(cases):
        raise ValueError("评测用例不能为空，且 id 必须唯一")
    return cases


def evaluate_trial(case: EvalCase, trial: int, result: StoryboardRun) -> Trial:
    check = None
    if result.storyboard is not None:
        narration_chars = sum(len(shot.narration) for shot in result.storyboard.shots)
        max_chars = max_narration_chars(case.seconds)
        fill_ratio = narration_chars / max_chars
        check = NarrationFillCheck(
            narration_chars, max_chars, fill_ratio, case.min_narration_fill,
            fill_ratio >= case.min_narration_fill,
        )
    return Trial(
        case_id=case.id,
        trial=trial,
        run_dir=str(result.run_dir),
        status=result.status,
        repair_rounds=result.repair_rounds,
        round_error_codes=result.round_error_codes,
        narration_fill=check,
        model=result.model,
        prompt_version=result.prompt_version,
        prompt_fingerprint=result.prompt_fingerprint,
        served_model=result.served_model,
        round_served_models=result.round_served_models,
        cost=result.cost,
    )


def summarize_case(case: EvalCase, trials: list[Trial]) -> dict[str, int | float | None]:
    case_trials = [trial for trial in trials if trial.case_id == case.id]
    scored = [trial for trial in case_trials if trial.outcome != "execution_failed"]
    passed = [trial for trial in scored if trial.outcome == "passed"]
    return {
        "scored": len(scored),
        "passed": len(passed),
        "failed": len(scored) - len(passed),
        "execution_failures": len(case_trials) - len(scored),
        "first_round_passed": sum(trial.repair_rounds == 0 for trial in passed),
        "first_round_validated": sum(trial.status == "success" and trial.repair_rounds == 0 for trial in scored),
        "average_repair_rounds": sum(trial.repair_rounds for trial in scored) / len(scored) if scored else None,
    }


def run_eval(
    cases: list[EvalCase],
    *,
    repeat: int,
    thinking: Literal["enabled", "disabled"] | None,
) -> Path:
    timestamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    summary_dir = Path("runs") / f"eval-{timestamp}"
    summary_dir.mkdir(parents=True)
    summary_path = summary_dir / "summary.json"
    trials: list[Trial] = []
    completed = False
    abort_code: ModelCallErrorCode | None = None
    try:
        for case in cases:
            for trial in range(1, repeat + 1):
                result = run_storyboard(case.topic, case.seconds, thinking=thinking)
                trials.append(evaluate_trial(case, trial, result))
                if result.error_type in _BATCH_ABORT_CODES:
                    abort_code = result.error_type
                    raise EvalAborted(f"评测已中止（{abort_code}） {result.error_message}。汇总见 {summary_path}")
        completed = True
    finally:
        # 代码或落盘异常会中止评测，但已完成的试验仍可复盘。
        summaries = [(case, summarize_case(case, trials)) for case in cases]
        models = {trial.model for trial in trials}
        prompt_versions = {trial.prompt_version for trial in trials}
        cost = CostBreakdown(
            total=CostTotal.combine(trial.cost.total for trial in trials),
            first_round=CostTotal.combine(trial.cost.first_round for trial in trials),
            repair_rounds=CostTotal.combine(trial.cost.repair_rounds for trial in trials),
        )
        passed = sum(trial.outcome == "passed" for trial in trials)
        cost_per_pass_lower_bound = cost.total.known_cost_usd / passed if passed else None
        summary = {
            "completed": completed,
            "abort_code": abort_code,
            "repeat": repeat,
            "thinking": thinking,
            "model": next(iter(models)) if len(models) == 1 else None,
            "prompt_version": next(iter(prompt_versions)) if len(prompt_versions) == 1 else None,
            "cost": asdict(cost),
            "cost_per_pass_usd": None if cost.total.unknown_cost_calls else cost_per_pass_lower_bound,
            "cost_per_pass_lower_bound_usd": cost_per_pass_lower_bound,
            "trials": [dict(asdict(trial), outcome=trial.outcome) for trial in trials],
            "cases": [dict(case.model_dump(), **counts) for case, counts in summaries],
        }
        summary_path.write_text(json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    for case, counts in summaries:
        scored = counts["scored"]
        average = counts["average_repair_rounds"]
        average_text = "—" if average is None else f"{average:.2f}"
        print(
            f"{case.id}（{case.seconds} 秒）"
            f" | 通过 {counts['passed']}/{scored}"
            f" | 首轮通过 {counts['first_round_passed']}/{scored}"
            f" | 首轮过校验 {counts['first_round_validated']}/{scored}"
            f" | 平均修复轮数 {average_text}"
            f" | 执行失败 {counts['execution_failures']}"
        )
    print(summary_path)
    return summary_path


def main() -> int:
    parser = argparse.ArgumentParser(description="重复运行分镜评测并保存汇总")
    parser.add_argument("--repeat", type=int, required=True, help="每题运行次数")
    parser.add_argument("--thinking", choices=("enabled", "disabled"), help="显式设置 DeepSeek 思考模式")
    args = parser.parse_args()
    if args.repeat <= 0:
        parser.error("--repeat 必须是正整数")
    try:
        run_eval(load_cases(), repeat=args.repeat, thinking=args.thinking)
    except EvalAborted as exc:
        print(exc, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
