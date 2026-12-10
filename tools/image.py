"""调用 MiniMax image-01 并下载生成的图片。"""

from dataclasses import dataclass
from io import BytesIO
from typing import Literal

import httpx
from PIL import Image

from tools.minimax import Currency, MiniMaxClient, MiniMaxError, json_object, response_id

MODEL = "image-01"
RATE_LIMIT_DELAYS = (1.0, 2.0)


def image_payload(prompt: str, *, seed: int, width: int = 1280, height: int = 720) -> dict:
    payload = {"model": MODEL, "prompt": prompt, "seed": seed, "n": 1, "response_format": "url"}
    if (width, height) == (1280, 720):
        payload["aspect_ratio"] = "16:9"
    else:
        payload.update(width=width, height=height)
    return payload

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


class ImageToolError(MiniMaxError):
    retryable_provider_codes = frozenset({1002})

    def __init__(
        self,
        *,
        code: str,
        provider_code: int | None = None,
        http_status: int | None = None,
        trace_id: str | None = None,
        metadata: ImageMetadata | None = None,
    ) -> None:
        super().__init__(
            code=code, provider_code=provider_code, http_status=http_status,
            trace_id=metadata.trace_id if metadata else trace_id,
        )
        self.metadata = metadata


class MiniMaxImageTool(MiniMaxClient):
    error_type = ImageToolError
    provider_codes = _PROVIDER_CODES
    trace_field = "id"

    def generate(
        self, prompt: str, *, seed: int, width: int = 1280, height: int = 720
    ) -> GeneratedImage:
        if not prompt.strip() or len(prompt) > 1500 or type(seed) is not int or not -(2**63) <= seed < 2**63:
            raise ImageToolError(code="invalid_request")
        if any(type(side) is not int or not 512 <= side <= 2048 or side % 8 for side in (width, height)):
            raise ImageToolError(code="invalid_request")

        body = self._request_with_retry(
            "/v1/image_generation", image_payload(prompt, seed=seed, width=width, height=height),
            delays=RATE_LIMIT_DELAYS,
        )
        trace_id = response_id(body, self.trace_field)
        success_count = json_object(body.get("metadata")).get("success_count")
        if str(success_count) == "0":
            raise ImageToolError(code="no_image", trace_id=trace_id)
        if str(success_count) != "1":
            raise ImageToolError(code="invalid_response", trace_id=trace_id)

        cost, currency = self._estimate_cost(MODEL)
        # image-01 的成功响应没有 model 字段，使用请求中指定的实际模型。
        metadata = ImageMetadata(model=MODEL, seed=seed, trace_id=trace_id, cost=cost, currency=currency)
        urls = json_object(body.get("data")).get("image_urls")
        if not isinstance(urls, list) or len(urls) != 1 or not isinstance(urls[0], str):
            raise ImageToolError(code="invalid_response", metadata=metadata)
        return GeneratedImage(content=self._download(urls[0], metadata), metadata=metadata)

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
