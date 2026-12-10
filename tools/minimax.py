"""MiniMax 出图和配音共用的连接、响应检查和站点报价。"""

import os
from collections.abc import Callable, Mapping
from decimal import Decimal
from time import sleep
from typing import ClassVar, Literal, Self

import httpx

DEFAULT_BASE_URL = "https://api.minimaxi.com"
Currency = Literal["CNY", "USD"]

# 图片按张，语音统一换算成每万计费字符。
# 国内站 https://platform.minimax.cn/docs/pricing/overview
# 国际站 https://platform.minimax.io/docs/pricing/overview
_DOMESTIC_PRICES = {"image-01": Decimal("0.025"), "speech-2.8-turbo": Decimal("2")}
_PRICES_BY_HOST: dict[str, tuple[Currency, dict[str, Decimal]]] = {
    "api.minimaxi.com": ("CNY", _DOMESTIC_PRICES),
    "api.minimax.cn": ("CNY", _DOMESTIC_PRICES),
    "api.minimax.io": ("USD", {"image-01": Decimal("0.0035"), "speech-2.8-turbo": Decimal("0.6")}),
}
_HTTP_CODES = {
    400: "invalid_request",
    401: "authentication",
    402: "insufficient_balance",
    403: "authentication",
    422: "invalid_request",
    429: "rate_limited",
}


class MiniMaxError(Exception):
    retryable_provider_codes: ClassVar[frozenset[int]] = frozenset()

    def __init__(
        self,
        *,
        code: str,
        provider_code: int | None = None,
        http_status: int | None = None,
        trace_id: str | None = None,
    ) -> None:
        super().__init__(code)
        self.code = code
        self.provider_code = provider_code
        self.http_status = http_status
        self.trace_id = trace_id

    @property
    def retryable(self) -> bool:
        return is_explicit_rate_limit(self)


def is_explicit_rate_limit(error: MiniMaxError) -> bool:
    # 只有明确拒绝生成的业务限流才允许重发，结果未知时可能已计费。
    return error.code == "rate_limited" and error.provider_code in type(error).retryable_provider_codes


def json_object(value: object) -> dict:
    return value if isinstance(value, dict) else {}


def response_id(body: dict, field: str) -> str | None:
    value = body.get(field)
    return value if isinstance(value, str) and value else None


class MiniMaxClient:
    error_type: ClassVar[type[MiniMaxError]] = MiniMaxError
    provider_codes: ClassVar[Mapping[int, str]] = {}
    trace_field: ClassVar[str] = "trace_id"

    def __init__(
        self,
        *,
        client: httpx.Client,
        api_key: str,
        base_url: str = DEFAULT_BASE_URL,
        wait: Callable[[float], None] = sleep,
    ) -> None:
        if not api_key.strip():
            raise self.error_type(code="config_missing")
        try:
            url = httpx.URL(base_url)
        except httpx.InvalidURL:
            raise self.error_type(code="config_invalid") from None
        if url.scheme != "https" or not url.host or url.userinfo or url.query or url.fragment:
            raise self.error_type(code="config_invalid")
        self._base_url = str(url).rstrip("/")
        self._host = url.host
        self._api_key = api_key.strip()
        self._client = client
        self._wait = wait

    @classmethod
    def from_env(cls, *, client: httpx.Client) -> Self:
        return cls(
            client=client,
            api_key=os.environ.get("MINIMAX_API_KEY", ""),
            base_url=os.environ.get("MINIMAX_BASE_URL", DEFAULT_BASE_URL).strip(),
        )

    def _estimate_cost(
        self, model: str, *, units: int | None = 1, units_per_price: int = 1
    ) -> tuple[float | None, Currency | None]:
        site = _PRICES_BY_HOST.get(self._host)
        if site is None or units is None:
            return None, None
        currency, prices = site
        price = prices.get(model)
        if price is None:
            return None, None
        return float(price * units / units_per_price), currency

    def _request_with_retry(
        self,
        path: str,
        payload: dict,
        *,
        delays: tuple[float, ...],
    ) -> dict:
        for delay in delays:
            try:
                return self._request(path, payload)
            except MiniMaxError as exc:
                if not is_explicit_rate_limit(exc):
                    raise
                self._wait(delay)
        return self._request(path, payload)

    def _request(self, path: str, payload: dict) -> dict:
        return self._check_response(self._send("POST", path, json=payload))

    def _send(self, method: str, path: str, **kwargs) -> httpx.Response:
        try:
            return self._client.request(
                method, self._base_url + path,
                headers={"Authorization": f"Bearer {self._api_key}"},
                follow_redirects=False,
                **kwargs,
            )
        except httpx.TimeoutException:
            raise self.error_type(code="timeout") from None
        except httpx.RequestError:
            raise self.error_type(code="network") from None

    def _check_response(self, response: httpx.Response) -> dict:
        try:
            body = json_object(response.json())
        except ValueError:
            body = {}
        status = json_object(body.get("base_resp")).get("status_code")
        trace_id = response_id(body, self.trace_field)
        if type(status) is int and status != 0:
            raise self.error_type(
                code=self.provider_codes.get(status, "provider_error"),
                provider_code=status,
                http_status=response.status_code,
                trace_id=trace_id,
            )
        if not response.is_success:
            raise self.error_type(
                code=_HTTP_CODES.get(response.status_code, "provider_error"),
                http_status=response.status_code,
                trace_id=trace_id,
            )
        if type(status) is not int:
            raise self.error_type(code="invalid_response", trace_id=trace_id)
        return body
