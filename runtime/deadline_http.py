"""在读取响应体时执行共享的单调时钟截止时间。"""

from collections.abc import Callable, Iterator
from time import monotonic

import httpx


class _DeadlineStream(httpx.SyncByteStream):
    def __init__(self, stream: httpx.SyncByteStream, check_deadline: Callable[[], None]) -> None:
        self._stream = stream
        self._check_deadline = check_deadline

    def __iter__(self) -> Iterator[bytes]:
        for chunk in self._stream:
            try:
                self._check_deadline()
            except httpx.ReadTimeout:
                self.close()
                raise
            yield chunk

    def close(self) -> None:
        self._stream.close()


class DeadlineTransport(httpx.BaseTransport):
    def __init__(
        self, deadline: float, *, transport: httpx.BaseTransport | None = None, clock: Callable[[], float] = monotonic,
    ) -> None:
        self._deadline = deadline
        self._transport = transport if transport is not None else httpx.HTTPTransport()
        self._clock = clock

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        def check_deadline() -> None:
            if self._clock() >= self._deadline:
                raise httpx.ReadTimeout("模型调用已达到传输总时限", request=request)

        check_deadline()
        response = self._transport.handle_request(request)
        assert isinstance(response.stream, httpx.SyncByteStream)
        response.stream = _DeadlineStream(response.stream, check_deadline)
        return response

    def close(self) -> None:
        self._transport.close()
