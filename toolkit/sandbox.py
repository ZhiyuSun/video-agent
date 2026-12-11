"""示意图子进程的教学级执行边界和 PNG 产物校验。"""

import os
import stat
import subprocess
import sys
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile

from PIL import Image

from runtime.redaction import run_redactor
from tools.process import kill_process_group

MAX_CODE_LENGTH = 16_000
MAX_DIAGNOSTIC_LENGTH = 2_000
MAX_FILE_BYTES = 8 * 1024**2
MAX_PIXELS = 4096**2


class DiagramError(Exception):
    """脚本未生成可用的示意图。"""


class DiagramTimeout(DiagramError):
    """脚本超过墙钟时限。"""


def render_diagram(code: str, *, sandbox_dir: Path, timeout: float = 20) -> bytes:
    if os.name != "posix":
        raise DiagramError("示意图执行器需要 POSIX 进程组和资源限制")
    # JSON 的 Unicode 转义可能解码出无法编码为 UTF-8 的孤立代理项。
    try:
        source = code.encode("utf-8")
    except UnicodeEncodeError:
        raise DiagramError("绘图代码必须是有效的 UTF-8 文本") from None

    sandbox_dir.mkdir(exist_ok=True)
    with TemporaryDirectory(dir=sandbox_dir) as directory:
        scratch = Path(directory).resolve()
        env = {"PATH": os.defpath, "MPLBACKEND": "Agg"}
        with TemporaryFile(dir=scratch) as stderr:
            with subprocess.Popen(
                [sys.executable, "-I", "-B", "-"], cwd=scratch, env=env, start_new_session=True,
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=stderr,
            ) as process:
                try:
                    process.communicate(input=source, timeout=timeout)
                except BaseException as exc:
                    kill_process_group(process)
                    if isinstance(exc, subprocess.TimeoutExpired):
                        raise DiagramTimeout("绘图代码执行超时") from None
                    raise
            if process.returncode != 0:
                # 只读 stderr 的尾部，留出 UTF-8 和脱敏所需空间。
                size = stderr.seek(0, os.SEEK_END)
                stderr.seek(max(0, size - MAX_DIAGNOSTIC_LENGTH * 8))
                diagnostic = stderr.read(MAX_DIAGNOSTIC_LENGTH * 8).decode("utf-8", errors="replace")
                tail = run_redactor()(diagnostic).strip()[-MAX_DIAGNOSTIC_LENGTH:]
                raise DiagramError(tail or f"绘图子进程退出（{process.returncode}）")
        return _read_png(scratch / "out.png")


def _read_png(path: Path) -> bytes:
    try:
        info = path.lstat()
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_FILE_BYTES:
            raise DiagramError("out.png 必须是 8 MiB 以内的普通文件")
        with path.open("rb") as file:
            content = file.read(MAX_FILE_BYTES + 1)
        if len(content) > MAX_FILE_BYTES:
            raise DiagramError("out.png 超出文件大小上限")
        with Image.open(BytesIO(content), formats=["PNG"]) as image:
            if image.width * image.height > MAX_PIXELS or image.is_animated:
                raise DiagramError("out.png 必须是单帧图片，像素数不超过 4096 × 4096")
            image.verify()
        with Image.open(BytesIO(content), formats=["PNG"]) as image:
            image.load()
    except FileNotFoundError:
        raise DiagramError("绘图代码没有生成 out.png") from None
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        raise DiagramError("out.png 不是可以解码的 PNG") from None
    return content
