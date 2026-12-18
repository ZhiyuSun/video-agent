"""将逻辑模型请求按顺序路由到主模型和备用模型。"""

import os
from dataclasses import dataclass, field
from typing import Literal

from llm_types import Message, ModelCallError, ModelCallErrorCode

from . import llm
from .pricing import AttemptBilling
from .retry import TransportAttempts


_FALLBACK_BY_CODE: dict[ModelCallErrorCode, bool] = {
    "config_missing": False,  # 缺少必填配置，需要调用方补齐。
    "config_invalid": False,  # 配置无效，需要调用方修正。
    "authentication": False,  # 认证或权限问题需要人工处理。
    "insufficient_balance": False,  # 账户余额不足需要人工处理。
    "invalid_request": False,  # 换模型仍会发送相同的请求和参数。
    "rate_limited": True,  # 备用模型可能有独立的限流配额。
    "overloaded": True,  # 备用模型可能仍有可用容量。
    "timeout": True,  # 备用模型可能在剩余时间内回答。
    "network": True,  # 备用路由可以使用另一个可达的接口地址。
    "truncated": False,  # 输出被截断，优先调整生成预算或输入。
    "invalid_response": True,  # 备用接口可能返回符合协议的响应。
    "api_error": False,  # 错误原因不明，缺乏切换可以解决的依据。
}


@dataclass(kw_only=True)
class RouteTransport(TransportAttempts):
    route: int
    model: str | None
    error_type: ModelCallErrorCode | None = None
    billing_attempts: list[AttemptBilling] = field(default_factory=list)


@dataclass
class GatewayTransport(TransportAttempts):
    routes: list[RouteTransport] = field(default_factory=list)
    served_model: str | None = None
    served_route: int | None = None


class ModelGateway:
    def __init__(self, logical_model: str, *, thinking: Literal["enabled", "disabled"] | None = None) -> None:
        env = os.environ.copy()
        primary = {name: env.get(name, "").strip() for name in ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL")}
        if logical_model == "animation_review":
            primary["LLM_MODEL"] = env.get("LLM_ANIMATION_REVIEW_MODEL", "").strip() or primary["LLM_MODEL"]
        routes = [primary]
        fallback_model = env.get("LLM_FALLBACK_MODEL", "").strip()
        if fallback_model:
            fallback = {
                "LLM_BASE_URL": env.get("LLM_FALLBACK_BASE_URL", "").strip() or primary["LLM_BASE_URL"],
                "LLM_API_KEY": env.get("LLM_FALLBACK_API_KEY", "").strip() or primary["LLM_API_KEY"],
                "LLM_MODEL": fallback_model,
            }
            if fallback != primary:
                routes.append(fallback)

        routes_by_name = {
            "storyboard": routes, "highlights": routes, "clip_review": routes,
            "clip_query": routes, "channel_memory": routes, "knowledge_animation": routes, "animation_review": routes,
        }
        self._routes = [llm.OpenAIChatModel(thinking=thinking, config=config) for config in routes_by_name[logical_model]]
        self._vision_routes = [
            env.get(name, "").strip().lower() in {"1", "true"}
            for name in ("LLM_SUPPORTS_VISION", "LLM_FALLBACK_SUPPORTS_VISION")
        ]
        self.model = self._routes[0].model
        self.request_parameters = self._routes[0].request_parameters
        self.last_transport = GatewayTransport()

    def __call__(self, messages: list[Message], *, deadline: float | None = None) -> str:
        round_deadline = llm.monotonic() + llm.CALL_TIMEOUT_SECONDS
        if deadline is not None:
            round_deadline = min(round_deadline, deadline)
        transport = self.last_transport = GatewayTransport()
        has_images = any(
            block["type"] == "image_url"
            for message in messages if isinstance(message["content"], list) for block in message["content"]
        )
        routes = [
            (index, route) for index, route in enumerate(self._routes, start=1)
            if not has_images or self._vision_routes[index - 1]
        ]
        if not routes:
            raise ModelCallError("审片看图需要配置支持图片的模型路由", code="config_invalid", retryable=False)
        for index, route in routes:
            error_type = None
            try:
                content = route(messages, deadline=round_deadline)
            except ModelCallError as exc:
                error_type = exc.code
                # 重试结束才会走到这里。保留最后一路的原始错误，供评测决定是否中止。
                if index == routes[-1][0] or not _FALLBACK_BY_CODE[exc.code] or llm.monotonic() >= round_deadline:
                    raise
            else:
                transport.served_model = route.last_served_model or route.model
                transport.served_route = index
                return content
            finally:
                stats = route.last_transport
                transport.routes.append(RouteTransport(
                    route=index, model=route.model, error_type=error_type,
                    attempt_count=stats.attempt_count, error_codes=stats.error_codes, wait_seconds=stats.wait_seconds,
                    billing_attempts=route.last_billing,
                ))
                transport.attempt_count += stats.attempt_count
                transport.error_codes.extend(stats.error_codes)
                transport.wait_seconds += stats.wait_seconds

        raise AssertionError("逻辑模型至少需要一条路由")

    def redact(self, text: str) -> str:
        for route in self._routes:
            text = route.redact(text)
        return text
