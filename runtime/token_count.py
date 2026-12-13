"""使用 DeepSeek 公布的 V4 tokenizer 估算文本输入用量。"""

from collections.abc import Callable
from io import BytesIO
from pathlib import Path
from zipfile import ZipFile

import httpx
from tokenizers import Tokenizer

from toolkit.cache import CACHE_ROOT, write_atomic

TOKENIZER_NAME = "deepseek-v4"
_ARCHIVE_URL = "https://cdn.deepseek.com/api-docs/deepseek_v4_tokenizer.zip"
_MEMBER = "deepseek_v4_tokenizer/tokenizer.json"


def load_token_counter(path: Path | None = None) -> Callable[[str], int]:
    if path is None:
        path = CACHE_ROOT / "tokenizers" / f"{TOKENIZER_NAME}.json"
        if not path.is_file():
            response = httpx.get(_ARCHIVE_URL, timeout=30, follow_redirects=True)
            response.raise_for_status()
            with ZipFile(BytesIO(response.content)) as archive:
                content = archive.read(_MEMBER)
            tokenizer = Tokenizer.from_str(content.decode("utf-8"))
            path.parent.mkdir(parents=True, exist_ok=True)
            write_atomic(path, content)
        else:
            tokenizer = Tokenizer.from_file(str(path))
    else:
        tokenizer = Tokenizer.from_file(str(path))

    def count(text: str) -> int:
        return len(tokenizer.encode(text, add_special_tokens=False).ids)

    return count
