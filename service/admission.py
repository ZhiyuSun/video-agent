"""上传准入与按邀请码持久化的每日配额。"""

import hashlib
import sqlite3
from collections.abc import Iterator
from contextlib import closing, contextmanager
from datetime import datetime
from hmac import compare_digest
from pathlib import Path

from anyio import open_file
from fastapi import HTTPException, Request

from tools.ffmpeg import FFmpeg, FFmpegError, MediaInfo

MAX_UPLOAD_BYTES = 1_000_000_000
MAX_VIDEO_SECONDS = 30 * 60
DAILY_LIMIT = 3
# 禁止把播放列表、concat 脚本等能够引用其他输入的文件交给媒体解析器。
UPLOAD_FORMATS = "mov,matroska,webm,avi,mpegts,flv"


class Admission:
    def __init__(self, db_path: Path, codes: tuple[str, ...]) -> None:
        self.db_path = db_path
        self.codes = tuple(code.encode() for code in codes)
        with closing(sqlite3.connect(self.db_path)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS quota (
                day TEXT, invite TEXT, used INTEGER NOT NULL,
                PRIMARY KEY (day, invite)
            )""")

    def authorize(self, request: Request) -> str:
        code = request.headers.get("x-invite-code", "").strip().encode()
        if not any(compare_digest(code, allowed) for allowed in self.codes):
            raise HTTPException(403, "邀请码错误")
        return hashlib.sha256(code).hexdigest()

    def authorize_upload(self, request: Request) -> str:
        invite = self.authorize(request)
        if request.headers.get("x-own-content") != "true":
            raise HTTPException(422, "请确认视频是本人内容")
        if request.headers.get("content-type") != "application/octet-stream":
            raise HTTPException(415, "请直接上传视频文件")
        return invite

    @contextmanager
    def reserve(self, invite: str) -> Iterator[None]:
        day = datetime.now().astimezone().date().isoformat()
        with closing(sqlite3.connect(self.db_path)) as db, db:
            result = db.execute("""
                INSERT INTO quota (day, invite, used) VALUES (?, ?, 1)
                ON CONFLICT(day, invite) DO UPDATE SET used = used + 1 WHERE used < ?
            """, (day, invite, DAILY_LIMIT))
            if result.rowcount == 0:
                raise HTTPException(429, "这个邀请码今天已用完 3 次")
            yield

    def check_available(self, invite: str) -> None:
        day = datetime.now().astimezone().date().isoformat()
        with closing(sqlite3.connect(self.db_path)) as db:
            row = db.execute("SELECT used FROM quota WHERE day = ? AND invite = ?", (day, invite)).fetchone()
        if row and row[0] >= DAILY_LIMIT:
            raise HTTPException(429, "这个邀请码今天已用完 3 次")


async def save_upload(request: Request, destination: Path) -> None:
    size = 0
    declared = request.headers.get("content-length")
    if declared is not None:
        try:
            declared_size = int(declared)
        except ValueError:
            raise HTTPException(400, "无效的上传大小") from None
        if declared_size > MAX_UPLOAD_BYTES:
            raise HTTPException(413, "视频不能超过 1 GB")
    async with await open_file(destination, "wb") as stream:
        async for chunk in request.stream():
            size += len(chunk)
            if size > MAX_UPLOAD_BYTES:
                raise HTTPException(413, "视频不能超过 1 GB")
            await stream.write(chunk)
    if not size:
        raise HTTPException(422, "请上传视频文件")


def probe_upload(file: Path) -> MediaInfo:
    try:
        info = FFmpeg(file.parent, clip_input_formats=UPLOAD_FORMATS).probe(file)
    except FFmpegError:
        raise HTTPException(422, "无法读取视频，请上传支持的视频格式") from None
    if not info.has_audio or not info.has_video:
        raise HTTPException(422, "视频必须同时包含画面和音频")
    if info.duration > MAX_VIDEO_SECONDS:
        raise HTTPException(422, "视频时长不能超过 30 分钟")
    return info
