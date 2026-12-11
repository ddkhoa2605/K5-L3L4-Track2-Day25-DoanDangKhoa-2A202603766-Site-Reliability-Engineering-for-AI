"""Tracing setup shared by both services.

Everything comes from the standard OTEL_* environment variables:
OTEL_SERVICE_NAME (read by the SDK resource), OTEL_EXPORTER_OTLP_ENDPOINT (read
by the exporter), OTEL_TRACES_SAMPLER / OTEL_TRACES_SAMPLER_ARG (read by the
TracerProvider).
"""
from fastapi import FastAPI
from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.grpc.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor


def setup_tracing(app: FastAPI) -> trace.Tracer:
    """Export spans over OTLP and create a SERVER span per request, continuing
    the caller's W3C `traceparent` when there is one."""
    provider = TracerProvider()
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    trace.set_tracer_provider(provider)
    FastAPIInstrumentor.instrument_app(app, excluded_urls="health", exclude_spans=["receive", "send"])
    return trace.get_tracer(__name__)
