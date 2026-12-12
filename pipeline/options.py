"""出图、配音和成片命令共用的付费选项。"""

import argparse
from pathlib import Path


def add_bgm_option(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--bgm", type=Path, help="运行目录内的背景音乐文件")


def _non_negative_int(value: str) -> int:
    number = int(value)
    if number < 0:
        raise argparse.ArgumentTypeError("付费调用上限必须是非负整数")
    return number


def add_paid_call_limit(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--paid-call-limit", type=_non_negative_int, metavar="N",
        help="该 run 的付费调用总上限，默认镜头数 × 2，缓存命中免费",
    )
