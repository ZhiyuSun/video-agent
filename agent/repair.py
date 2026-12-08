"""把分镜校验错误整理成发给模型的修复指令。"""

import json

from .validation import ValidationIssue


def build_repair_message(issues: list[ValidationIssue]) -> str:
    return (
        "上一份分镜输出未通过校验。\n"
        f"校验错误：{json.dumps(issues, ensure_ascii=False)}\n"
        "请保留原任务的主题、目标时长和已经正确的内容，逐项修正以上错误。"
        "只返回修正后的完整分镜 JSON，不要添加解释或 Markdown 代码围栏。"
    )
