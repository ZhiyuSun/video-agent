"""在离线浏览器中验证并截图模型生成的动画。"""

import hashlib
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from decimal import Decimal
from io import BytesIO
from math import ceil
from pathlib import Path

from PIL import Image

from render.preview import FPS, TEMPLATE
from render.theme import AnimationTheme
from tools.ffmpeg import HEIGHT, WIDTH, FFmpegError

_HOST = Path(__file__).with_name("animation_host.js")
_CSP = ("default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
        "worker-src blob:; connect-src 'none'; base-uri 'none'; form-action 'none'")
_BLOCKED = re.compile(
    r"\b(?:Math\s*\.\s*random|Date\s*\.\s*now|setTimeout|setInterval|requestAnimationFrame|"
    r"transition|fetch|XMLHttpRequest|WebSocket|importScripts|Worker|SharedWorker)\b"
)


class AnimationRejected(FFmpegError):
    """生成代码失败，可将简短原因反馈给模型。"""


def chromium_sandbox_enabled() -> bool:
    value = os.environ.get("ANIMATION_CHROMIUM_SANDBOX", "1")
    if value not in {"0", "1"}:
        raise FFmpegError("ANIMATION_CHROMIUM_SANDBOX 必须为 0 或 1")
    return value == "1"


def parse_body(raw: str) -> str:
    source = raw.strip()
    fenced = re.fullmatch(r"```(?:javascript|js)?[ \t]*\n(.*?)\n```", source, flags=re.DOTALL)
    if fenced:
        source = fenced[1].strip()
    if not source or len(source) > 16000:
        raise AnimationRejected("函数体必须非空且最多 16000 字符")
    blocked = list(dict.fromkeys(_BLOCKED.findall(source)))
    if blocked:
        raise AnimationRejected("出现禁用标记：" + "、".join(blocked))
    return source


class AnimationPage:
    def __init__(self, page, error_type, problems: list[str]) -> None:
        self.page = page
        self.error_type = error_type
        self.problems = problems

    def frame(self, t: float) -> bytes:
        try:
            self.page.evaluate("t => paintAnimation(t)", t)
            png = self.page.screenshot(timeout=5000)
        except self.error_type as exc:
            message = str(exc).splitlines()[0] if str(exc) else type(exc).__name__
            raise AnimationRejected(f"t={t:.3f} 秒页面错误：{message[:350]}") from exc
        if self.problems:
            raise AnimationRejected(f"t={t:.3f} 秒页面错误：{self.problems[0][:350]}")
        return png

    def restart(self) -> None:
        self.page.evaluate("() => restartAnimation()")


@contextmanager
def animation_page(body: str, lines: list[dict], *, theme: AnimationTheme | None = None) -> Iterator[AnimationPage]:
    try:
        from playwright.sync_api import Error, sync_playwright
    except ModuleNotFoundError as exc:
        if exc.name != "playwright":
            raise
        raise FFmpegError("请先安装 requirements-render.txt 和 Playwright Chromium") from exc

    html = TEMPLATE.read_text(encoding="utf-8").replace(
        '<meta charset="utf-8">', f'<meta charset="utf-8"><meta http-equiv="Content-Security-Policy" content="{_CSP}">',
        1,
    )
    style = ("<style>svg .large {font-size:52px;font-weight:700} svg .small {font-size:27px}"
             "main svg {display:block} svg text:not([fill]) {fill:var(--ink)}</style>")
    with sync_playwright() as playwright:
        try:
            browser = playwright.chromium.launch(chromium_sandbox=chromium_sandbox_enabled(),
                                                 args=["--disable-partial-raster"],
                                                 env={"PATH": os.defpath, "HOME": str(Path.home())})
        except Error as exc:
            raise FFmpegError(f"无法启动隔离的 Chromium：{str(exc).splitlines()[0]}") from exc
        try:
            context = browser.new_context(offline=True, service_workers="block", accept_downloads=False,
                                          viewport={"width": WIDTH, "height": HEIGHT}, device_scale_factor=1)
            problems: list[str] = []

            def reject_request(route) -> None:
                problems.append("禁止外部网络请求")
                route.abort()

            context.route("**/*", reject_request)
            page = context.new_page()
            page.on("pageerror", lambda error: problems.append(str(error)))
            page.set_content(html + style)
            page.evaluate(_HOST.read_text(encoding="utf-8"), {
                "body": body, "lines": lines, "theme": theme.model_dump(exclude_none=True) if theme else None,
            })
            page.evaluate("() => document.fonts.ready.then(() => true)")
            yield AnimationPage(page, Error, problems)
        finally:
            browser.close()


def _pixel_hash(png: bytes) -> bytes:
    with Image.open(BytesIO(png)) as image:
        return hashlib.sha256(image.convert("RGBA").tobytes()).digest()


def validate_motion(page: AnimationPage, duration: Decimal) -> int:
    samples = [i / 2 for i in range(int(duration * 2) + 1) if Decimal(i) / 2 < duration]
    # 逐段末尾可能没有落在 0.5 秒边界上，另取最后一个输出帧。
    last = (ceil(duration * FPS) - 1) / FPS
    samples = sorted(set(samples + [max(0, last)]))
    cold = {}
    violations = {}
    for t in samples:
        page.restart()
        try:
            cold[t] = _pixel_hash(page.frame(t))
        except AnimationRejected as exc:
            reason = str(exc).partition("页面错误：")[2]
            # SVG 内容问题可跨句一次报告；超时和其他运行错误立即停止。
            if not any(marker in reason for marker in ("超出每帧文字预算", "SVG 不支持", "SVG 文字须使用")):
                raise
            violations.setdefault(reason, str(exc))
            if len(violations) >= 4:
                break
    if violations:
        raise AnimationRejected("\n".join(violations.values()))
    page.restart()
    for t in reversed(samples):
        if cold[t] != _pixel_hash(page.frame(t)):
            raise AnimationRejected(f"t={t:.3f} 秒冷跳与热跳像素不一致")
    if len(set(cold.values())) < 2:
        raise AnimationRejected("整条时间轴的采样画面相同，请写出主体的可见运动")
    return len(samples)
