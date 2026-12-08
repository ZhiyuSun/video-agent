"""OpenAI 兼容的 Chat Completions 客户端。"""

import os
from typing import cast

from openai import APIError, APIStatusError, OpenAI
from openai.types.chat import ChatCompletion, ChatCompletionMessageParam

from llm_types import Message


class ModelCallError(RuntimeError):
    """模型服务配置、请求或响应有误。"""


def call_model(messages: list[Message]) -> str:
    """发送聊天消息并返回首条回复的正文。"""
    # 调用时读取配置，导入模块和运行 agent 的测试都无需准备密钥。
    config = {
        name: os.environ.get(name, "").strip()
        for name in ("LLM_BASE_URL", "LLM_API_KEY", "LLM_MODEL")
    }
    missing = [name for name, value in config.items() if not value]
    if missing:
        raise ModelCallError(f"缺少环境变量：{', '.join(missing)}")

    base_url = config["LLM_BASE_URL"].rstrip("/")
    if not base_url.startswith(("https://", "http://")):
        raise ModelCallError("LLM_BASE_URL 必须是 HTTP 或 HTTPS 接口地址")

    # 每轮只发一次请求。分镜校验失败时，由 agent 决定是否发起修复轮次。
    try:
        with OpenAI(
            base_url=base_url,
            api_key=config["LLM_API_KEY"],
            timeout=60,
            max_retries=0,
        ) as client:
            completion = client.chat.completions.create(
                model=config["LLM_MODEL"],
                # 共享的文本消息符合 SDK 的聊天消息格式，cast 只供类型检查。
                messages=cast("list[ChatCompletionMessageParam]", messages),
            )
    except APIStatusError as exc:
        error = f"模型接口返回 HTTP {exc.status_code}"
        # 只取服务端的 message 字段，避免输出整个响应体或回显的密钥。
        detail = exc.body.get("message") if isinstance(exc.body, dict) else None
        if isinstance(detail, str) and detail.strip():
            detail = detail.strip().replace(config["LLM_API_KEY"], "[已隐藏]")
            error = f"{error}：{detail}"
        raise ModelCallError(error) from None
    except APIError:
        raise ModelCallError("模型接口调用失败") from None

    if not isinstance(completion, ChatCompletion) or not completion.choices:
        raise ModelCallError("模型接口响应缺少 choices[0]")
    choice = completion.choices[0]
    if choice.finish_reason == "length":
        raise ModelCallError("模型输出被长度限制截断（finish_reason=length）")

    message = choice.message
    if message is None:
        raise ModelCallError("模型接口响应缺少 choices[0].message")
    content = message.content
    if not isinstance(content, str):
        raise ModelCallError("模型接口响应的 choices[0].message.content 必须是字符串")
    # 空字符串和纯空白交给 agent 校验，并按已有的 JSON 修复流程记录。
    return content
