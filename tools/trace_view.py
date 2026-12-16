"""Print a clip run's local trace without displaying its model payloads."""

import argparse
import json
from collections import defaultdict
from pathlib import Path


def _print_tree(rows: list[dict]) -> None:
    children = defaultdict(list)
    ids = {row["span_id"] for row in rows}
    for row in sorted(rows, key=lambda row: row["started_at"]):
        parent = row["parent_id"]
        children[parent if parent in ids else None].append(row)

    def summarize(row: dict) -> tuple[float, int]:
        cost = row["attributes"].get("cost")
        if cost is not None:
            return cost["known_cost_usd"], cost["unknown_cost_calls"]
        known, unknown = 0.0, int(row["name"] == "model.call")
        for child in children[row["span_id"]]:
            child_cost, child_unknown = summarize(child)
            known += child_cost
            unknown += child_unknown
        return known, unknown

    def show(row: dict, prefix: str, last: bool) -> None:
        attrs = row["attributes"]
        cost, unknown = summarize(row)
        fee = f"${cost:.8f}" if cost or not unknown else "未知"
        if unknown and cost:
            fee += f" + {unknown} 次未知"
        status = f" [ERROR {attrs.get('error_type', '')}]" if row["status"] == "error" else ""
        labels = []
        for key in ("chunk", "candidate", "model", "stop_reason"):
            if attrs.get(key) is not None:
                labels.append(f"{key}={attrs[key]}")
        if "first_id" in attrs:
            labels.append(f"ids={attrs['first_id']}–{attrs['last_id']}")
        if row["name"] == "highlights.chunk" and "start" in attrs:
            labels.append(f"time={attrs['start']:.2f}–{attrs['end']:.2f}s")
        if row["name"] == "skill.select":
            labels.append("candidates=" + ", ".join(attrs["candidates"]))
            if "selected" in attrs:
                labels.append(f"selected={attrs['selected']}")
                labels.append("reason=" + json.dumps(attrs["reason"], ensure_ascii=False))
        if row["name"] == "skill.load":
            for key in ("skill", "path", "size_bytes", "sha256"):
                if key in attrs:
                    labels.append(f"{key}={attrs[key]}")
        label = f" ({', '.join(labels)})" if labels else ""
        print(f"{prefix}{'└── ' if last else '├── '}{row['name']}{label}  {row['elapsed_seconds']:.3f}s  {fee}{status}")
        nested = children[row["span_id"]]
        for index, child in enumerate(nested):
            show(child, prefix + ("    " if last else "│   "), index == len(nested) - 1)

    print(rows[0]["trace_id"])
    for index, row in enumerate(children[None]):
        show(row, "", index == len(children[None]) - 1)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path)
    args = parser.parse_args(argv)
    try:
        with (args.run_dir / "trace.jsonl").open(encoding="utf-8") as stream:
            rows = [json.loads(line) for line in stream if line.endswith("\n")]
    except (OSError, ValueError) as exc:
        parser.exit(1, f"读取 Trace 失败：{exc}\n")
    if not rows:
        parser.exit(1, "这次运行还没有完整的 span 记录\n")
    _print_tree(rows)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
