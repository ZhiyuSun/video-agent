"""比较审片前后与 Claude 高光标注的时间一致率。"""

import argparse
import json
from dataclasses import dataclass
from decimal import Decimal
from fractions import Fraction
from pathlib import Path

from toolkit.artifacts import write_run_record

IOU_THRESHOLD = Fraction(1, 2)
FILLER_THRESHOLD = Fraction(3, 10)
MAX_AGENT_CLIPS = 5


@dataclass(frozen=True)
class Span:
    start: Fraction
    end: Fraction

    def __post_init__(self) -> None:
        if not 0 <= self.start < self.end:
            raise ValueError("区间必须满足 0 <= start < end")

    @property
    def duration(self) -> Fraction:
        return self.end - self.start

    def overlap(self, other: "Span") -> Fraction:
        return max(Fraction(0), min(self.end, other.end) - max(self.start, other.start))

    def iou(self, other: "Span") -> Fraction:
        overlap = self.overlap(other)
        return overlap / (self.duration + other.duration - overlap)


def _span(start: int | Decimal, end: int | Decimal) -> Span:
    if type(start) not in (int, Decimal) or type(end) not in (int, Decimal):
        raise ValueError("时间必须是 JSON 数字，单位为秒")
    return Span(Fraction(start), Fraction(end))


def _spans(rows: list[dict]) -> list[Span]:
    return [_span(row["start"], row["end"]) for row in rows]


def score(
    clips: list[Span], labels: dict[str, Span], filler_regions: list[Span],
) -> dict:
    comparisons = [
        [(clip.iou(label), label_id) for label_id, label in labels.items()]
        for clip in clips
    ]
    pairs = sorted(
        ((iou, index, label_id)
         for index, options in enumerate(comparisons)
         for iou, label_id in options if iou >= IOU_THRESHOLD),
        key=lambda pair: (-pair[0], pair[1], pair[2]),
    )
    matches: dict[int, str] = {}
    used_labels: set[str] = set()
    for _, index, label_id in pairs:
        if index not in matches and label_id not in used_labels:
            matches[index] = label_id
            used_labels.add(label_id)

    details = []
    for index, clip in enumerate(clips):
        iou, nearest_id = min(comparisons[index], key=lambda pair: (
            -pair[0],
            abs(clip.start - labels[pair[1]].start) + abs(clip.end - labels[pair[1]].end),
            pair[1],
        ))
        nearest = labels[nearest_id]
        max_filler_overlap = max((clip.overlap(region) for region in filler_regions), default=Fraction(0))
        filler_ratio = max_filler_overlap / clip.duration
        details.append({
            "index": index + 1,
            "start": float(clip.start),
            "end": float(clip.end),
            "nearest_label_id": nearest_id,
            "iou": float(iou),
            "start_delta_seconds": float(clip.start - nearest.start),
            "end_delta_seconds": float(clip.end - nearest.end),
            "matched_label_id": matches.get(index),
            "max_filler_overlap_ratio": float(filler_ratio),
            "filler_misclip": filler_ratio > FILLER_THRESHOLD,
        })

    return {
        "clip_count": len(clips),
        "matched_count": len(matches),
        "precision": len(matches) / len(clips) if clips else 0.0,
        "recall": len(used_labels) / len(labels),
        "recall_limit": min(MAX_AGENT_CLIPS, len(labels)) / len(labels),
        "filler_misclip_count": sum(row["filler_misclip"] for row in details),
        "details": details,
    }


def _read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"), parse_float=Decimal)


def evaluate(run_dir: Path, labels_path: Path) -> dict:
    annotation = _read_json(labels_path)
    labeled_highlights = annotation["highlights"]
    labels = {row["id"]: _span(row["start"], row["end"]) for row in labeled_highlights}
    if not labels or len(labels) != len(labeled_highlights) or any(
        not isinstance(label_id, str) or not label_id.strip() for label_id in labels
    ):
        raise ValueError("高光标注至少需要一条，且每条的 id 必须是非空且唯一的字符串")
    filler_regions = [_span(*row["range"]) for row in annotation["filler_regions"]]

    report = {
        "label_count": len(labels),
        "max_agent_clips": MAX_AGENT_CLIPS,
        "iou_threshold": float(IOU_THRESHOLD),
        "filler_overlap_threshold": float(FILLER_THRESHOLD),
    }
    for stage in ("highlights", "clips"):
        manifest = _read_json(run_dir / f"{stage}.json")
        report[stage] = score(_spans(manifest[stage]), labels, filler_regions)
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path, help="包含 highlights.json 和 clips.json 的运行目录")
    parser.add_argument("--labels", type=Path, required=True, help="本地标注 JSON 路径")
    args = parser.parse_args(argv)
    output = args.run_dir / "clip_eval.json"
    try:
        report = evaluate(args.run_dir, args.labels.expanduser())
        write_run_record(output, report)
    except (OSError, ValueError, TypeError, KeyError) as exc:
        parser.exit(1, f"切片评估失败：{exc}\n")

    label_count = report["label_count"]
    limit = min(report["max_agent_clips"], label_count)
    print("| 阶段 | P | R | 召回上限 | 误切水分数 |")
    print("| --- | ---: | ---: | ---: | ---: |")
    for stage in ("highlights", "clips"):
        row = report[stage]
        print(f"| {stage} | {row['precision']:.1%} ({row['matched_count']}/{row['clip_count']})"
              f" | {row['recall']:.1%} ({row['matched_count']}/{label_count})"
              f" | {row['recall_limit']:.1%} ({limit}/{label_count})"
              f" | {row['filler_misclip_count']} |")
    print(f"逐条明细见 {output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
