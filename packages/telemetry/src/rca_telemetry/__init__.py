"""OpenTelemetry setup: one trace per incident, one span per graph node and tool call.

Traces go to any OTLP/HTTP endpoint. Both self-hosted Arize Phoenix and Langfuse accept OTLP:

    # Phoenix (deploy/phoenix-compose.yaml):
    OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:6006
    # Langfuse:
    OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:3000/api/public/otel
    OTEL_EXPORTER_OTLP_HEADERS="Authorization=Basic <base64 pk:sk>"

With no endpoint configured, tracing stays a no-op (the agent only uses the OTel API).
"""

from __future__ import annotations

import os

__version__ = "0.0.0"

_configured = False


def setup_tracing(service_name: str = "rca-agent", endpoint: str | None = None) -> bool:
    """Configure an OTLP exporter if an endpoint is set. Returns True if tracing is active."""
    global _configured
    endpoint = endpoint or os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
    if _configured or not endpoint:
        return _configured
    from opentelemetry import trace
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    provider = TracerProvider(resource=Resource.create({"service.name": service_name}))
    url = endpoint.rstrip("/")
    if not url.endswith("/v1/traces"):
        url += "/v1/traces"
    provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=url)))
    trace.set_tracer_provider(provider)
    _configured = True
    return True


def setup_in_memory() -> object:
    """Tracing into memory (tests). Returns the InMemorySpanExporter."""
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    trace.set_tracer_provider(provider)
    return exporter
