from __future__ import annotations

import logging
import sys
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock
from typing import Any
from uuid import uuid4

from fastapi import FastAPI
from fastapi.responses import FileResponse, JSONResponse, Response
from opentelemetry.trace import SpanKind

from robe_svc_communication_email_gmail import telemetry
from robe_svc_communication_email_gmail.service import (
    EmailRetrievalService,
    InvalidMessage,
    EVENT_TYPE,
    REQUEST_CONTRACT_VERSION,
    REQUEST_TYPE,
    decode_push_message,
)

LOGGER = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncGenerator[None, None]:
    telemetry.configure_tracing()
    try:
        yield
    finally:
        telemetry.shutdown_tracing()


def create_app(service: EmailRetrievalService | None = None) -> FastAPI:
    app = FastAPI(lifespan=lifespan)
    active_service = service
    service_lock = Lock()

    def get_service() -> EmailRetrievalService:
        nonlocal active_service
        if active_service is None:
            with service_lock:
                if active_service is None:
                    active_service = EmailRetrievalService.from_environment()
        return active_service

    @app.get("/healthz")
    def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/.well-known/robe-service.json")
    def workbench_descriptor() -> dict[str, Any]:
        from robe_svc_communication_email_gmail.config import Settings

        config = Settings.from_environment()
        return {
            "schema_version": 1,
            "service": {
                "id": "robe-svc-communication-email-gmail",
                "name": "Gmail Email Retrieval",
                "description": "Receives email retrieval requests and publishes normalized email events.",
            },
            "health": {"path": "/healthz"},
            "messaging": {
                "provider": "google-cloud-pubsub",
                "project_id": config.project_id,
                "topics": [
                    {
                        "id": config.request_topic_id,
                        "name": "Email retrieval requests",
                        "role": "consumes",
                    },
                    {
                        "id": config.event_topic_id,
                        "name": "Retrieved email events",
                        "role": "publishes",
                    },
                    {
                        "id": config.dead_letter_topic_id,
                        "name": "Email retrieval dead letters",
                        "role": "dead_letter",
                    },
                ],
                "synthetic_templates": [
                    {
                        "id": "retrieval-request",
                        "name": "Synthetic email retrieval request",
                        "topic_id": config.request_topic_id,
                        "template_path": "/.well-known/synthetic/retrieval-request",
                        "contract_path": "/.well-known/contracts/email-retrieval-requested.v1.schema.json",
                        "benchmark_outputs": [
                            {"topic_id": config.event_topic_id, "event_type": EVENT_TYPE}
                        ],
                    }
                ],
                "subscriptions": [
                    {
                        "id": config.request_subscription_id,
                        "name": "Gmail retrieval requests",
                        "topic_id": config.request_topic_id,
                        "delivery": "push",
                        "endpoint": "/pubsub/push",
                    },
                    {
                        "id": config.dead_letter_subscription_id,
                        "name": "Gmail retrieval dead letters",
                        "topic_id": config.dead_letter_topic_id,
                        "delivery": "pull",
                    },
                ],
            },
        }

    @app.get("/.well-known/synthetic/retrieval-request")
    def synthetic_retrieval_request() -> dict[str, Any]:
        event_id = str(uuid4())
        fixture_identity = str(uuid4())
        return {
            "event_id": event_id,
            "event_type": REQUEST_TYPE,
            "contract_version": REQUEST_CONTRACT_VERSION,
            "occurred_at": datetime.now(timezone.utc).isoformat(),
            "source": "local-workbench",
            "correlation_id": event_id,
            "payload": {
                "email_identity": {
                    "provider": "gmail",
                    "source_account_id": f"synthetic-account-{fixture_identity}",
                    "source_message_id": f"gmail-fixture-{fixture_identity}",
                    "source_thread_id": f"gmail-thread-fixture-{fixture_identity}",
                }
            },
        }

    @app.get("/.well-known/contracts/email-retrieval-requested.v1.schema.json")
    def retrieval_request_contract() -> FileResponse:
        name = "email-retrieval-requested.v1.schema.json"
        installed = Path(sys.prefix) / "share" / "robe-svc-communication-email-gmail" / "contracts" / name
        source = Path(__file__).resolve().parents[2] / "contracts" / name
        path = installed if installed.is_file() else source
        if not path.is_file():
            raise RuntimeError("The installed retrieval-request contract is unavailable.")
        return FileResponse(path, media_type="application/schema+json")

    @app.get("/.well-known/contracts/email-retrieved.v2.schema.json")
    def retrieved_email_contract() -> FileResponse:
        name = "email-retrieved.v2.schema.json"
        installed = Path(sys.prefix) / "share" / "robe-svc-communication-email-gmail" / "contracts" / name
        source = Path(__file__).resolve().parents[2] / "contracts" / name
        path = installed if installed.is_file() else source
        if not path.is_file():
            raise RuntimeError("The installed retrieved-email v2 contract is unavailable.")
        return FileResponse(path, media_type="application/schema+json")

    @app.post("/pubsub/push")
    def receive_push(wrapper: dict[str, Any]) -> Response:
        try:
            message = wrapper.get("message")
            attributes = message.get("attributes", {}) if isinstance(message, dict) else {}
            context = telemetry.extract_trace_context(attributes) if isinstance(attributes, dict) else None
            with telemetry.get_tracer(__name__).start_as_current_span(
                "communication.email.retrieval.process",
                context=context,
                kind=SpanKind.CONSUMER,
                attributes={
                    "messaging.system": "gcp_pubsub",
                    "messaging.operation.type": "process",
                    "event.type": REQUEST_TYPE,
                },
                record_exception=False,
            ):
                request = decode_push_message(wrapper)
                event = get_service().handle(request)
        except InvalidMessage as error:
            LOGGER.warning(
                "Rejected invalid retrieval request error_type=%s",
                type(error).__name__,
            )
            return JSONResponse(status_code=400, content={"detail": "Invalid retrieval request."})
        LOGGER.info("Acknowledged retrieval request event_id=%s", request.event_id)
        return Response(status_code=204, headers={"X-Emitted-Event-Id": event["event_id"]})

    return app


app = create_app()
