"""在人工标注的时间区间上比较三种检索方式的 Recall@3。"""

import argparse
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from pipeline.retrieval import TOP_K, RetrievalIndex, load_embedder
from pipeline.transcript import Transcript
from tools.ffmpeg import resolve_run_path

ROUTES = ("bm25", "vector", "hybrid")


class Case(BaseModel):
    model_config = ConfigDict(strict=True, allow_inf_nan=False)
    id: str
    query: str = Field(min_length=1)
    start: float = Field(ge=0)
    end: float = Field(gt=0)


class Annotations(BaseModel):
    model_config = ConfigDict(strict=True)
    video: str
    audio_sha256: str
    cases: list[Case] = Field(min_length=1)


def evaluate(index: RetrievalIndex, cases: list[Case]) -> list[dict]:
    rows = []
    for case in cases:
        results = index.search(case.query)
        # 时间端点相接没有覆盖内容，必须有正长度的交集。
        hits = {
            route: any(item.start < case.end and item.end > case.start for item in getattr(results, route))
            for route in ROUTES
        }
        rows.append({"id": case.id, **hits})
    return rows


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path)
    parser.add_argument("--cases", type=Path, default=Path(__file__).with_name("retrieval.json"))
    args = parser.parse_args(argv)
    try:
        run = args.run_dir.resolve()
        transcript = Transcript.model_validate_json(resolve_run_path(run, run / "transcript.json").read_bytes())
        annotations = Annotations.model_validate_json(args.cases.read_bytes())
        if annotations.audio_sha256 != transcript.audio_sha256:
            raise ValueError("召回标注与当前 transcript.json 的音频哈希不匹配")
        if not transcript.segments or any(
            not case.start < case.end <= transcript.segments[-1].end for case in annotations.cases
        ):
            raise ValueError("标注区间超出字幕时间轴或起止顺序错误")
        index = RetrievalIndex(transcript, load_embedder())
        rows = evaluate(index, annotations.cases)
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(1, f"召回评测失败：{exc}\n")

    print(f"{len(index.passages)} 个检索窗口，{'命中' if index.cache_hit else '新建'}向量索引")
    print("| 用例 | BM25 | 向量 | 混合 |\n| --- | ---: | ---: | ---: |")
    for row in rows:
        hits = " | ".join("✓" if row[route] else "—" for route in ROUTES)
        print(f"| {row['id']} | {hits} |")
    counts = [sum(row[route] for row in rows) for route in ROUTES]
    rates = " | ".join(f"{count}/{len(rows)} ({count / len(rows):.1%})" for count in counts)
    print(f"| Recall@{TOP_K} | {rates} |")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
