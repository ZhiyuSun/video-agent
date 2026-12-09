"""调用 MiniMax image-01 并下载生成的图片。"""

import os
from collections.abc import Callable
from dataclasses import dataclass
from io import BytesIO
from time import sleep
from typing import Literal

import httpx
from PIL import Image

MODEL = "image-01"
DEFAULT_BASE_URL = "https://api.minimaxi.com"
RATE_LIMIT_DELAYS = (1.0, 2.0)

Currency = Literal["CNY", "USD"]

# image-01 单张标价，按出图请求的 host 选择币种。
# 国内站 https://platform.minimax.cn/docs/pricing/overview
# 国际站 https://platform.minimax.io/docs/pricing/overview
_PRICES_BY_HOST: dict[str, tuple[float, Currency]] = {
    "api.minimaxi.com": (0.025, "CNY"),
    "api.minimax.io": (0.0035, "USD"),
}

ImageErrorCode = Literal[
    "config_missing", "config_invalid", "invalid_request", "authentication",
    "insufficient_balance", "rate_limited", "content_sensitive", "no_image",
    "provider_error", "invalid_response", "timeout", "network", "download_failed",
]

_PROVIDER_CODES: dict[int, ImageErrorCode] = {
    1002: "rate_limited",
    1004: "authentication",
    2049: "authentication",
    1008: "insufficient_balance",
    1026: "content_sensitive",
    2013: "invalid_request",
}
_HTTP_CODES: dict[int, ImageErrorCode] = {
    400: "invalid_request",
    401: "authentication",
    402: "insufficient_balance",
    403: "authentication",
    422: "invalid_request",
    429: "rate_limited",
}


@dataclass(frozen=True)
class ImageMetadata:
    model: str
    seed: int
    trace_id: str | None
    cost: float | None = None
    currency: Currency | None = None


@dataclass(frozen=True)
class GeneratedImage:
    content: bytes
    metadata: ImageMetadata


class ImageToolError(Exception):
    def __init__(
        self,
        *,
        code: ImageErrorCode,
        provider_code: int | None = None,
        http_status: int | None = None,
        trace_id: str | None = None,
        metadata: ImageMetadata | None = None,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.provider_code = provider_code
        self.http_status = http_status
        self.trace_id = metadata.trace_id if metadata else trace_id
        self.metadata = metadata


def _object(value: object) -> dict:
    return value if isinstance(value, dict) else {}


class MiniMaxImageTool:
    def __init__(
        self,
        *,
        client: httpx.Client,
        api_key: str,
        base_url: str = DEFAULT_BASE_URL,
        wait: Callable[[float], None] = sleep,
    ) -> None:
        if not api_key.strip():
            raise ImageToolError(code="config_missing")
        try:
            url = httpx.URL(base_url)
        except httpx.InvalidURL:
            raise ImageToolError(code="config_invalid") from None
        if url.scheme != "https" or not url.host or url.userinfo or url.query or url.fragment:
            raise ImageToolError(code="config_invalid")
        self._endpoint = str(url).rstrip("/") + "/v1/image_generation"
        self._host = url.host
        self._api_key = api_key.strip()
        self._client = client
        self._wait = wait

    @classmethod
    def from_env(cls, *, client: httpx.Client) -> "MiniMaxImageTool":
        return cls(
            client=client,
            api_key=os.environ.get("MINIMAX_API_KEY", ""),
            base_url=os.environ.get("MINIMAX_BASE_URL", DEFAULT_BASE_URL).strip(),
        )

    def generate(
        self, prompt: str, *, seed: int, width: int = 1280, height: int = 720
    ) -> GeneratedImage:
        if not prompt.strip() or len(prompt) > 1500 or type(seed) is not int or not -(2**63) <= seed < 2**63:
            raise ImageToolError(code="invalid_request")
        if any(type(side) is not int or not 512 <= side <= 2048 or side % 8 for side in (width, height)):
            raise ImageToolError(code="invalid_request")

        payload = {"model": MODEL, "prompt": prompt, "seed": seed, "n": 1, "response_format": "url"}
        if (width, height) == (1280, 720):
            payload["aspect_ratio"] = "16:9"
        else:
            payload.update(width=width, height=height)

        for attempt in range(len(RATE_LIMIT_DELAYS) + 1):
            try:
                body = self._request(payload)
                break
            except ImageToolError as exc:
                # 只有 MiniMax 明确拒绝的 1002 可以重发付费请求。
                if exc.provider_code != 1002 or attempt == len(RATE_LIMIT_DELAYS):
                    raise
                self._wait(RATE_LIMIT_DELAYS[attempt])

        trace_id = self._trace_id(body)
        success_count = _object(body.get("metadata")).get("success_count")
        if str(success_count) == "0":
            raise ImageToolError(code="no_image", trace_id=trace_id)
        if str(success_count) != "1":
            raise ImageToolError(code="invalid_response", trace_id=trace_id)

        cost, currency = _PRICES_BY_HOST.get(self._host, (None, None))
        # image-01 的成功响应没有 model 字段，使用请求中指定的实际模型。
        metadata = ImageMetadata(model=MODEL, seed=seed, trace_id=trace_id, cost=cost, currency=currency)
        urls = _object(body.get("data")).get("image_urls")
        if not isinstance(urls, list) or len(urls) != 1 or not isinstance(urls[0], str):
            raise ImageToolError(code="invalid_response", metadata=metadata)
        return GeneratedImage(content=self._download(urls[0], metadata), metadata=metadata)

    @staticmethod
    def _trace_id(body: dict) -> str | None:
        value = body.get("id")
        return value if isinstance(value, str) and value else None

    def _request(self, payload: dict) -> dict:
        try:
            response = self._client.post(
                self._endpoint,
                json=payload,
                headers={"Authorization": f"Bearer {self._api_key}"},
                follow_redirects=False,
            )
        except httpx.TimeoutException:
            raise ImageToolError(code="timeout") from None
        except httpx.RequestError:
            raise ImageToolError(code="network") from None

        try:
            body = _object(response.json())
        except ValueError:
            body = {}
        status = _object(body.get("base_resp")).get("status_code")
        trace_id = self._trace_id(body)
        if type(status) is int and status != 0:
            raise ImageToolError(
                code=_PROVIDER_CODES.get(status, "provider_error"),
                provider_code=status,
                http_status=response.status_code,
                trace_id=trace_id,
            )
        if not response.is_success:
            raise ImageToolError(
                code=_HTTP_CODES.get(response.status_code, "provider_error"),
                http_status=response.status_code,
                trace_id=trace_id,
            )
        if type(status) is not int:
            raise ImageToolError(code="invalid_response", trace_id=trace_id)
        return body

    def _download(self, url: str, metadata: ImageMetadata) -> bytes:
        try:
            download_url = httpx.URL(url)
        except httpx.InvalidURL:
            raise ImageToolError(code="invalid_response", metadata=metadata) from None
        if download_url.scheme != "https" or not download_url.host or download_url.userinfo:
            raise ImageToolError(code="invalid_response", metadata=metadata)
        try:
            # Bearer 只加在生成请求上，下载使用 CDN 自带的签名 URL。
            response = self._client.get(download_url, auth=None, follow_redirects=True)
            response.raise_for_status()
            with Image.open(BytesIO(response.content)) as image:
                result = BytesIO()
                if image.mode in {"CMYK", "YCbCr"}:
                    image = image.convert("RGB")
                image.save(result, format="PNG")
                return result.getvalue()
        except (httpx.HTTPError, OSError, ValueError, Image.DecompressionBombError):
            # 已生成的图可能已计费，保留 trace 和费用，绝不回头重发生成请求。
            raise ImageToolError(code="download_failed", metadata=metadata) from None
