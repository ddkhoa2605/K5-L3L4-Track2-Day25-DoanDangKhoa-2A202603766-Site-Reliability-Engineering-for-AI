"""weather-tool-service: a tiny HTTP tool with fault injection."""
import asyncio

from fastapi import FastAPI
from fastapi.responses import JSONResponse

from telemetry import setup_tracing

SLOW_RESPONSE_S = 3.0  # longer than the agent's client timeout

app = FastAPI(title="weather-tool-service")
setup_tracing(app)


@app.get("/health")
async def health():
    return {"ok": True}


@app.get("/weather")
async def weather(city: str = "Hanoi", fault: str | None = None):
    if fault == "tool_error":
        return JSONResponse({"error": "upstream weather API failed"}, status_code=500)
    await asyncio.sleep(SLOW_RESPONSE_S if fault == "tool_timeout" else 0.05)
    return {"location": city, "temperature": "28C", "condition": "Sunny"}
