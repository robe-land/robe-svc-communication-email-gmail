from __future__ import annotations

import logging
import os
from collections.abc import Mapping

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.sdk.trace.sampling import ALWAYS_ON
from opentelemetry.trace import Tracer
from opentelemetry.trace.propagation.tracecontext import TraceContextTextMapPropagator

logger = logging.getLogger(__name__)
_propagator = TraceContextTextMapPropagator()
_provider: TracerProvider | None = None


def configure_tracing() -> None:
    global _provider
    if _provider is not None or not (
        os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
        or os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT")
    ):
        return

    try:
        exporter = OTLPSpanExporter(timeout=2)
    except (OSError, ValueError) as error:
        logger.error("OpenTelemetry tracing is disabled: OTLP exporter configuration failed: %s", error)
        return

    provider = TracerProvider(
        resource=Resource.create({
            "service.name": os.environ.get("OTEL_SERVICE_NAME", "robe-svc-communication-email-gmail"),
        }),
        sampler=ALWAYS_ON,
    )
    provider.add_span_processor(BatchSpanProcessor(
        exporter,
        max_queue_size=256,
        max_export_batch_size=64,
        schedule_delay_millis=1000,
        export_timeout_millis=2000,
    ))
    trace.set_tracer_provider(provider)
    _provider = provider


def shutdown_tracing() -> None:
    if _provider is not None:
        _provider.shutdown()


def get_tracer(name: str) -> Tracer:
    return trace.get_tracer(name)


def extract_trace_context(attributes: Mapping[str, object]) -> Context:
    carrier = {
        key: value
        for key in ("traceparent", "tracestate")
        if isinstance((value := attributes.get(key)), str) and len(value) <= 512
    }
    return _propagator.extract(carrier)


def inject_trace_context() -> dict[str, str]:
    carrier: dict[str, str] = {}
    _propagator.inject(carrier)
    return carrier
