"""ai-agent-service: calls the weather tool over HTTP, then a mock LLM."""
import asyncio
import os
import random
from typing import Literal

import httpx
from fastapi import FastAPI
from fastapi.responses import JSONResponse
from opentelemetry import trace
from opentelemetry.propagate import inject
from opentelemetry.trace import SpanKind, Status, StatusCode
from pydantic import BaseModel

from telemetry import setup_tracing

TOOL_URL = os.environ["WEATHER_TOOL_URL"]
TOOL_TIMEOUT_S = 1.0
TOOL_MAX_ATTEMPTS = 3
BACKOFF_BASE_S = 0.2
BACKOFF_CAP_S = 1.0
LLM_MODEL = "mock-llm"

app = FastAPI(title="ai-agent-service")
tracer = setup_tracing(app)


class ChatRequest(BaseModel):
    query: str
    fault: Literal["tool_error", "tool_timeout", "llm_error"] | None = None


class ToolUnavailable(Exception):
    """The tool kept failing with a transient error."""


class LLMError(Exception):
    """The model call failed."""


def backoff_delay(retry: int) -> float:
    """Exponential backoff with full jitter and a ceiling (retry starts at 1)."""
    return random.uniform(0, min(BACKOFF_CAP_S, BACKOFF_BASE_S * 2 ** (retry - 1)))


async def call_weather_tool(city: str, fault: str | None) -> dict:
    """GET the weather, one CLIENT span per attempt. Only 5xx is retried; a
    timeout propagates (and is recorded on the span as an exception event)."""
    params = {"city": city} | ({"fault": fault} if fault else {})
    url = httpx.URL(f"{TOOL_URL}/weather", params=params)
    async with httpx.AsyncClient(timeout=TOOL_TIMEOUT_S) as client:
        for attempt in range(TOOL_MAX_ATTEMPTS):
            if attempt:
                await asyncio.sleep(backoff_delay(attempt))
            with tracer.start_as_current_span("GET /weather", kind=SpanKind.CLIENT) as span:
                span.set_attributes({
                    "http.request.method": "GET",
                    "url.full": str(url),
                    "server.address": url.host,
                    "server.port": url.port or 80,
                })
                if attempt:
                    span.set_attribute("http.request.resend_count", attempt)
                headers: dict[str, str] = {}
                inject(headers)  # W3C traceparent of this CLIENT span
                response = await client.get(url, headers=headers)
                span.set_attribute("http.response.status_code", response.status_code)
                if response.status_code < 500:
                    response.raise_for_status()
                    return response.json()
                span.set_attribute("error.type", str(response.status_code))
                span.set_status(Status(StatusCode.ERROR))
    raise ToolUnavailable(f"weather tool failed {TOOL_MAX_ATTEMPTS} times")


async def call_llm(prompt: str, fail: bool) -> str:
    """Mock model call, traced with the GenAI semantic conventions. Prompt and
    answer text are deliberately not recorded: they may contain PII."""
    with tracer.start_as_current_span(f"chat {LLM_MODEL}", kind=SpanKind.CLIENT) as span:
        input_tokens = max(1, len(prompt) // 4)
        span.set_attributes({
            "gen_ai.operation.name": "chat",
            "gen_ai.provider.name": "mock",
            "gen_ai.request.model": LLM_MODEL,
            "gen_ai.usage.input_tokens": input_tokens,
        })
        await asyncio.sleep(random.uniform(0.15, 0.35))
        if fail:
            raise LLMError("model backend returned an error")
        answer = "Thời tiết tại Hà Nội hôm nay 28°C, có nắng."
        span.set_attribute("gen_ai.usage.output_tokens", len(answer) // 4)
        return answer


def error(status: int, message: str) -> JSONResponse:
    return JSONResponse({"status": "error", "error": message}, status_code=status)


@app.get("/health")
async def health():
    return {"ok": True}


@app.post("/chat")
async def chat(request: ChatRequest):
    # Only the length of the query is recorded, never its content.
    trace.get_current_span().set_attribute("app.query.length", len(request.query))
    tool_fault = request.fault if request.fault in ("tool_error", "tool_timeout") else None
    try:
        weather = await call_weather_tool("Hanoi", tool_fault)
        answer = await call_llm(f"{request.query}\n{weather}", fail=request.fault == "llm_error")
    except ToolUnavailable:
        return error(503, "weather tool unavailable")
    except httpx.TimeoutException:
        return error(504, "weather tool timed out")
    except httpx.TransportError:
        return error(503, "weather tool unreachable")
    except LLMError:
        return error(502, "model call failed")
    return {"status": "success", "response": answer}
