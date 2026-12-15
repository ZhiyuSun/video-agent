"""Local spans for the clip pipeline."""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from llm_types import Message, ModelCall
from toolkit.artifacts import write_atomic

from .gateway import ModelGateway
from .pricing import CostTotal, TokenUsage
from .redaction import redact_text_values, run_redactor


@dataclass
class _Span:
    run_dir: Path
    span_id: str


_current: ContextVar[_Span | None] = ContextVar("clip_trace_span", default=None)


@contextmanager
def span(name: str, *, run_dir: Path | None = None, **attributes: object) -> Iterator[dict[str, object]]:
    parent = _current.get()
    directory = run_dir.resolve() if run_dir is not None else parent.run_dir if parent else None
    if directory is None:
        raise ValueError("A root span requires a run directory")
    current = _Span(directory, uuid4().hex)
    token = _current.set(current)
    started_at = datetime.now(timezone.utc).isoformat()
    start = perf_counter()
    status = "ok"
    try:
        yield attributes
    except BaseException as exc:
        status = "error"
        attributes["error_type"] = getattr(exc, "code", type(exc).__name__)
        raise
    finally:
        _current.reset(token)
        record = {
            "trace_id": directory.name,
            "span_id": current.span_id,
            "parent_id": parent.span_id if parent and parent.run_dir == directory else None,
            "name": name,
            "started_at": started_at,
            "elapsed_seconds": perf_counter() - start,
            "status": status,
            "attributes": redact_text_values(attributes, run_redactor()),
        }
        try:
            with (directory / "trace.jsonl").open("a", encoding="utf-8") as stream:
                stream.write(json.dumps(record, ensure_ascii=False) + "\n")
        except OSError:
            if status != "error":
                raise


def call_traced(model: ModelCall, messages: list[Message]) -> str:
    with span("model.call") as details:
        current = _current.get()
        assert current is not None
        gateway = model if isinstance(model, ModelGateway) else None
        details["model"] = gateway.model if gateway else None
        output = None
        error = None
        try:
            output = model(messages)
            return output
        except BaseException as exc:
            error = {"type": getattr(exc, "code", type(exc).__name__), "message": str(exc)}
            raise
        finally:
            transport = gateway.last_transport if gateway else None
            routes = getattr(transport, "routes", [])
            attempts = [
                attempt for route in routes for attempt in route.billing_attempts
            ]
            usage = TokenUsage.combine(attempt.usage for attempt in attempts if attempt.usage is not None)
            details.update(
                model=getattr(transport, "served_model", None) or details["model"],
                tokens=asdict(usage) if usage is not None else None,
                cost=asdict(CostTotal.from_attempts(attempts)) if attempts else None,
                retry_count=sum(max(0, route.attempt_count - 1) for route in routes) if transport is not None else None,
                attempt_count=getattr(transport, "attempt_count", None),
                routes=[{"model": route.model, "attempt_count": route.attempt_count,
                         "error_codes": route.error_codes} for route in routes],
            )
            redact_model = gateway.redact if gateway else str
            redact_run = run_redactor()
            payload = redact_text_values(
                {"input": messages, "output": output, "error": error},
                lambda value: redact_run(redact_model(value)),
            )
            path = current.run_dir / "trace" / f"{current.span_id}.json"
            details["payload"] = f"trace/{path.name}"
            try:
                path.parent.mkdir(exist_ok=True)
                write_atomic(path, (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))
            except OSError:
                details.pop("payload")
                if error is None:
                    raise
