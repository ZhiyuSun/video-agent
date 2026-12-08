"""OpenAI 兼容的 Chat Completions 客户端。"""

import json
import os
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from agent.generation import Message


class ModelCallError(RuntimeError):
    """模型服务配置、请求或响应有误。"""


def call_model(messages: list[Message]) -> str:
    """发送聊天消息并返回首条回复的正文。"""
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

    request = Request(
        f"{base_url}/chat/completions",
        data=json.dumps({"model": config["LLM_MODEL"], "messages": messages}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    request.add_unredirected_header("Authorization", f"Bearer {config['LLM_API_KEY']}")
    try:
        with urlopen(request, timeout=60) as response:
            payload = json.load(response)
    except HTTPError as exc:
        raise ModelCallError(f"模型接口返回 HTTP {exc.code}") from None
    except (URLError, OSError):
        raise ModelCallError("模型接口连接或读取失败") from None
    except ValueError:
        raise ModelCallError("模型接口地址无效或响应不是合法 JSON") from None

    try:
        content = payload["choices"][0]["message"]["content"]
    except (KeyError, IndexError, TypeError):
        raise ModelCallError("模型接口响应缺少 choices[0].message.content") from None
    if not isinstance(content, str):
        raise ModelCallError("模型接口响应的 choices[0].message.content 必须是字符串")
    return content
