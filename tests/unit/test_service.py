from __future__ import annotations

import base64
import json
from concurrent.futures import Future
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator, FormatChecker
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from robe_svc_communication_email_gmail.app import create_app
from robe_svc_communication_email_gmail.fixtures import get_synthetic_message
from robe_svc_communication_email_gmail.gmail_api import GmailApiResponseTooLarge
from robe_svc_communication_email_gmail.normalization import normalize_gmail_message
from robe_svc_communication_email_gmail import telemetry
from robe_svc_communication_email_gmail import service as service_module
from robe_svc_communication_email_gmail.service import (
    EVENT_TYPE,
    EmailIdentity,
    EmailRetrievalService,
    InvalidMessage,
    RetrievalRequest,
    build_retrieved_event,
    decode_push_message,
    validate_request,
)


class FakePublisher:
    def __init__(self) -> None:
        self.messages: list[tuple[str, bytes, dict[str, str]]] = []

    def publish(self, topic: str, data: bytes, **attributes: str) -> Future[str]:
        self.messages.append((topic, data, attributes))
        future: Future[str] = Future()
        future.set_result(f"message-{len(self.messages)}")
        return future


def request_event(
    *,
    event_id: str | None = None,
    provider: str = "gmail",
    source_account_id: str = "synthetic-account-001",
    source_message_id: str = "gmail-fixture-001",
    source_thread_id: str | None = "gmail-thread-fixture-001",
    correlation_id: str | None = None,
) -> dict[str, Any]:
    email_identity = {
        "provider": provider,
        "source_account_id": source_account_id,
        "source_message_id": source_message_id,
    }
    if source_thread_id is not None:
        email_identity["source_thread_id"] = source_thread_id
    event = {
        "event_id": event_id or str(uuid4()),
        "event_type": "communication.email.retrieval.requested",
        "contract_version": "1",
        "occurred_at": "2026-03-08T12:00:00Z",
        "source": "synthetic-test-client",
        "payload": {"email_identity": email_identity},
    }
    if correlation_id is not None:
        event["correlation_id"] = correlation_id
    return event


def push_wrapper(
    event: dict[str, Any], attributes: dict[str, str] | None = None,
) -> dict[str, Any]:
    data = json.dumps(event).encode()
    message = {"data": base64.b64encode(data).decode("ascii")}
    if attributes is not None:
        message["attributes"] = attributes
    return {"message": message}


def test_normalization_prefers_plain_text_and_excludes_attachments() -> None:
    message = {
        "id": "fixture",
        "internalDate": "1772971200000",
        "payload": {
            "mimeType": "multipart/alternative",
            "parts": [
                {
                    "mimeType": "text/html",
                    "body": {"data": base64.urlsafe_b64encode(b"<p>HTML copy</p>").decode().rstrip("=")},
                },
                {
                    "mimeType": "text/plain",
                    "body": {"data": base64.urlsafe_b64encode(b"Plain copy").decode().rstrip("=")},
                },
                {
                    "mimeType": "text/plain",
                    "filename": "private.txt",
                    "body": {"data": base64.urlsafe_b64encode(b"Attachment").decode().rstrip("=")},
                },
            ],
        },
    }

    normalized = normalize_gmail_message(message)

    assert normalized["body"] == "Plain copy"
    assert normalized["receivedAt"] == "2026-03-08T12:00:00Z"


def test_normalization_strips_html_active_content_and_reports_external_body() -> None:
    html = b"<p>Hello</p><script>do not include</script>"
    encoded = base64.urlsafe_b64encode(html).decode().rstrip("=")
    normalized = normalize_gmail_message(
        {
            "id": "fixture",
            "payload": {
                "mimeType": "multipart/mixed",
                "parts": [
                    {"mimeType": "text/html", "body": {"data": encoded}},
                    {
                        "mimeType": "text/plain",
                        "body": {"attachmentId": "external", "size": 100},
                    },
                ],
            },
        }
    )

    assert normalized["body"] == "Hello"
    assert "external_body_unavailable" in normalized["warnings"]
    assert "do not include" not in normalized["body"]


def test_normalization_decodes_mime_encoded_sender_and_subject_headers() -> None:
    normalized = normalize_gmail_message(
        {
            "id": "gmail-fixture-encoded-header",
            "payload": {
                "headers": [
                    {"name": "From", "value": "=?UTF-8?Q?Robe_Example?= <sender@example.test>"},
                    {"name": "Subject", "value": "=?UTF-8?B?SW50ZXJ2aWV3?="},
                ],
            },
        }
    )

    assert normalized["sender"] == {"name": "Robe Example", "address": "sender@example.test"}
    assert normalized["subject"] == "Interview"


def test_repeated_retrievals_get_fresh_event_identity_for_same_email() -> None:
    publisher = FakePublisher()
    service = EmailRetrievalService(
        publisher=publisher,
        project_id="robe-local",
        event_topic_id="communication-email-retrieved",
    )
    request = decode_push_message(push_wrapper(request_event(event_id=str(uuid4()))))

    first = service.handle(request)
    second = service.handle(request)

    assert first["event_id"] != second["event_id"]
    assert UUID(first["event_id"])
    assert first["event_type"] == EVENT_TYPE
    assert first["contract_version"] == "2"
    assert first["payload"] == second["payload"]
    assert first["payload"]["email_identity"] == {
        "provider": "gmail",
        "source_account_id": "synthetic-account-001",
        "source_message_id": "gmail-fixture-001",
        "source_thread_id": "gmail-thread-fixture-001",
    }
    assert first["payload"]["body_text"] == "This is a synthetic email body."
    assert "message_id" not in first["payload"]
    assert publisher.messages[0][1] != publisher.messages[1][1]
    assert publisher.messages[0][0] == "projects/robe-local/topics/communication-email-retrieved"


def test_unknown_fixture_is_rejected_without_publishing() -> None:
    publisher = FakePublisher()
    service = EmailRetrievalService(
        publisher=publisher,
        project_id="robe-local",
        event_topic_id="communication-email-retrieved",
    )
    request = decode_push_message(
        push_wrapper(request_event(source_message_id="unknown"))
    )

    try:
        service.handle(request)
    except ValueError as error:
        assert "synthetic message does not exist" in str(error)
    else:
        raise AssertionError("Unknown fixture should be rejected.")

    assert publisher.messages == []


def test_push_route_acknowledges_after_publication_and_rejects_invalid_input() -> None:
    publisher = FakePublisher()
    service = EmailRetrievalService(
        publisher=publisher,
        project_id="robe-local",
        event_topic_id="communication-email-retrieved",
    )
    client = TestClient(create_app(service))
    response = client.post("/pubsub/push", json=push_wrapper(request_event()))
    invalid = client.post("/pubsub/push", json={"message": {"data": "%%%"} })

    assert response.status_code == 204
    assert response.headers["X-Emitted-Event-Id"]
    assert invalid.status_code == 400
    assert len(publisher.messages) == 1


def test_malformed_trace_context_does_not_reject_a_valid_request() -> None:
    publisher = FakePublisher()
    service = EmailRetrievalService(
        publisher=publisher,
        project_id="robe-local",
        event_topic_id="communication-email-retrieved",
    )
    client = TestClient(create_app(service))

    response = client.post(
        "/pubsub/push",
        json=push_wrapper(request_event(), {"traceparent": "malformed"}),
    )

    assert response.status_code == 204
    assert len(publisher.messages) == 1


def test_trace_context_covers_processing_and_is_not_mixed_with_event_identity(monkeypatch) -> None:
    publisher = FakePublisher()
    service = EmailRetrievalService(
        publisher=publisher,
        project_id="robe-local",
        event_topic_id="communication-email-retrieved",
    )
    provider = TracerProvider()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(telemetry, "get_tracer", provider.get_tracer)
    client = TestClient(create_app(service))

    with provider.get_tracer("test").start_as_current_span("workbench.publish") as parent:
        carrier = telemetry.inject_trace_context()
        response = client.post(
            "/pubsub/push",
            json=push_wrapper(request_event(), carrier),
        )

    assert response.status_code == 204
    spans = exporter.get_finished_spans()
    assert {
        "communication.email.retrieval.process",
        "email.retrieve",
        "email.normalize",
        "messaging.publish",
    } <= {span.name for span in spans}
    assert all(span.context.trace_id == parent.context.trace_id for span in spans)
    assert all(span.end_time >= span.start_time for span in spans)
    output_attributes = publisher.messages[0][2]
    assert output_attributes["traceparent"].split("-")[1] == f"{parent.context.trace_id:032x}"
    assert "traceparent" not in json.loads(publisher.messages[0][1])

    exported = repr([(span.name, span.attributes) for span in spans])
    assert "This is a synthetic email body." not in exported
    assert "synthetic-account-001" not in exported
    assert "gmail-fixture-001" not in exported
    provider.shutdown()


def test_workbench_descriptor_exposes_declared_identity_health_and_messaging(monkeypatch) -> None:
    for key, value in {
        "PUBSUB_PROJECT_ID": "robe-local",
        "REQUEST_TOPIC_ID": "communication-email-retrieval-requests",
        "EVENT_TOPIC_ID": "communication-email-retrieved",
        "REQUEST_SUBSCRIPTION_ID": "communication-email-gmail-retrieval-requests",
        "DEAD_LETTER_TOPIC_ID": "communication-email-retrieval-requests-dead-letter",
        "DEAD_LETTER_SUBSCRIPTION_ID": "communication-email-gmail-retrieval-dead-letters",
        "PUSH_ENDPOINT": "http://email-gmail:8000/pubsub/push",
    }.items():
        monkeypatch.setenv(key, value)

    descriptor = TestClient(create_app()).get("/.well-known/robe-service.json")

    assert descriptor.status_code == 200
    data = descriptor.json()
    assert data["schema_version"] == 1
    assert data["service"]["id"] == "robe-svc-communication-email-gmail"
    assert data["health"] == {"path": "/healthz"}
    assert data["messaging"]["project_id"] == "robe-local"
    assert data["messaging"]["synthetic_templates"][0]["topic_id"] == "communication-email-retrieval-requests"
    assert data["messaging"]["synthetic_templates"][0]["benchmark_outputs"] == [{
        "topic_id": "communication-email-retrieved",
        "event_type": "communication.email.retrieved",
    }]
    assert {topic["role"] for topic in data["messaging"]["topics"]} == {
        "consumes",
        "publishes",
        "dead_letter",
    }
    assert {
        (subscription["id"], subscription["topic_id"], subscription["delivery"])
        for subscription in data["messaging"]["subscriptions"]
    } == {
        (
            "communication-email-gmail-retrieval-requests",
            "communication-email-retrieval-requests",
            "push",
        ),
        (
            "communication-email-gmail-retrieval-dead-letters",
            "communication-email-retrieval-requests-dead-letter",
            "pull",
        ),
    }


def test_synthetic_template_uses_fresh_identity_and_authoritative_contract() -> None:
    client = TestClient(create_app())
    first = client.get("/.well-known/synthetic/retrieval-request").json()
    second = client.get("/.well-known/synthetic/retrieval-request").json()
    response = client.get("/.well-known/contracts/email-retrieval-requested.v1.schema.json")
    assert response.status_code == 200
    schema = response.json()
    assert schema == json.loads(
        (Path(__file__).parents[2] / "contracts/email-retrieval-requested.v1.schema.json").read_text()
    )
    validator = Draft202012Validator(schema, format_checker=FormatChecker())
    validator.validate(first)
    validator.validate(second)
    assert first["event_id"] != second["event_id"]
    assert first["correlation_id"] == first["event_id"]
    first_identity = first["payload"]["email_identity"]
    second_identity = second["payload"]["email_identity"]
    assert first_identity["source_account_id"] != second_identity["source_account_id"]
    assert first_identity["source_message_id"] != second_identity["source_message_id"]
    assert first_identity["source_thread_id"] != second_identity["source_thread_id"]
    first_fixture = get_synthetic_message(first_identity["source_message_id"])
    second_fixture = get_synthetic_message(second_identity["source_message_id"])
    assert first_fixture["id"] == first_identity["source_message_id"]
    assert second_fixture["id"] == second_identity["source_message_id"]
    assert first_fixture["payload"] == second_fixture["payload"]
    assert validate_request(first).event_id == first["event_id"]
    publisher = FakePublisher()
    service = EmailRetrievalService(
        publisher=publisher,
        project_id="robe-local",
        event_topic_id="communication-email-retrieved",
    )
    first_output = service.handle(validate_request(first))
    second_output = service.handle(validate_request(second))
    assert first_output["event_id"] != second_output["event_id"]
    assert first_output["causation_id"] == first["event_id"]
    assert second_output["causation_id"] == second["event_id"]
    assert first_output["correlation_id"] != second_output["correlation_id"]
    first["payload"]["email_identity"]["source_message_id"] = " "
    assert not validator.is_valid(first)


def test_retrieved_event_has_stable_envelope_and_normalized_fields() -> None:
    request = decode_push_message(push_wrapper(request_event(event_id="edc8aa79-26c4-4a14-8f31-99d8e6e5128c")))
    normalized = normalize_gmail_message(
        {
            "id": "gmail-fixture-001",
            "payload": {"headers": [], "mimeType": "text/plain", "body": {"data": ""}},
        }
    )
    event = build_retrieved_event(
        request, normalized, occurred_at="2026-03-08T12:00:00Z"
    )

    assert event["causation_id"] == request.event_id
    assert event["correlation_id"] == request.event_id
    assert event["occurred_at"] == "2026-03-08T12:00:00Z"
    assert event["contract_version"] == "2"
    assert event["payload"]["body_complete"] is True
    assert event["payload"]["partial_reason"] is None
    assert event["source"] == "robe-svc-communication-email-gmail"
    assert event["payload"]["email_identity"] == request.email_identity.as_payload()


def test_same_email_in_different_requests_keeps_business_identity_distinct_from_event_and_workflow() -> None:
    publisher = FakePublisher()
    service = EmailRetrievalService(
        publisher=publisher,
        project_id="robe-local",
        event_topic_id="communication-email-retrieved",
    )
    first_request = decode_push_message(
        push_wrapper(
            request_event(
                event_id="e4f10dd9-6724-445d-8180-4541d77112ae",
                correlation_id="workflow-first",
            )
        )
    )
    second_request = decode_push_message(
        push_wrapper(
            request_event(
                event_id="cb534077-8c37-4096-8a55-799b4e8cc5a8",
                correlation_id="workflow-second",
            )
        )
    )

    first = service.handle(first_request)
    second = service.handle(second_request)

    assert first["payload"]["email_identity"] == second["payload"]["email_identity"]
    assert first["event_id"] != second["event_id"]
    assert first["causation_id"] == first_request.event_id
    assert second["causation_id"] == second_request.event_id
    assert first["correlation_id"] == "workflow-first"
    assert second["correlation_id"] == "workflow-second"


def test_source_thread_identity_is_optional() -> None:
    request = decode_push_message(
        push_wrapper(request_event(source_thread_id=None))
    )
    normalized = normalize_gmail_message(
        {
            "id": "gmail-fixture-001",
            "payload": {"headers": [], "mimeType": "text/plain", "body": {"data": ""}},
        }
    )

    event = build_retrieved_event(
        request, normalized, occurred_at="2026-03-08T12:00:00Z"
    )

    assert event["payload"]["email_identity"] == {
        "provider": "gmail",
        "source_account_id": "synthetic-account-001",
        "source_message_id": "gmail-fixture-001",
    }


def test_retrieved_event_rejects_mismatched_live_thread_identity() -> None:
    request = decode_push_message(push_wrapper(request_event()))
    normalized = normalize_gmail_message(
        {
            "id": "gmail-fixture-001",
            "threadId": "unexpected-thread",
            "payload": {"headers": [], "mimeType": "text/plain", "body": {"data": ""}},
        }
    )

    with pytest.raises(InvalidMessage, match="thread identity"):
        build_retrieved_event(
            request, normalized, occurred_at="2026-03-08T12:00:00Z"
        )


def test_body_limit_is_reported_with_a_bounded_partial_prefix(monkeypatch) -> None:
    monkeypatch.setattr(service_module, "MAX_BODY_BYTES", 5)
    publisher = FakePublisher()
    request = decode_push_message(push_wrapper(request_event()))
    service = EmailRetrievalService(
        publisher=publisher,
        project_id="robe-gmail-private",
        event_topic_id="communication-email-retrieved-v2",
    )

    event = service.handle(request)

    assert event["payload"]["body_text"] == "This "
    assert event["payload"]["body_complete"] is False
    assert event["payload"]["partial_reason"] == "body_limit"
    assert "body_limit" in event["payload"]["normalization_warnings"]


def test_provider_response_guard_emits_identifiable_partial_event(monkeypatch) -> None:
    monkeypatch.setattr(service_module, "MAX_PROVIDER_RESPONSE_BYTES", 256)
    publisher = FakePublisher()
    request = decode_push_message(push_wrapper(request_event()))
    oversized_message = get_synthetic_message("gmail-fixture-001")
    oversized_message["large_provider_field"] = "x" * 512
    service = EmailRetrievalService(
        publisher=publisher,
        project_id="robe-gmail-private",
        event_topic_id="communication-email-retrieved-v2",
        message_retriever=lambda _: oversized_message,
        retrieval_mode="gmail_api",
    )

    event = service.handle(request)

    assert event["payload"]["body_text"] == ""
    assert event["payload"]["body_complete"] is False
    assert event["payload"]["partial_reason"] == "provider_response_limit"


def test_http_response_limit_emits_partial_result_without_response_body() -> None:
    publisher = FakePublisher()
    request = decode_push_message(push_wrapper(request_event()))

    def too_large_response(_request):
        raise GmailApiResponseTooLarge()

    service = EmailRetrievalService(
        publisher=publisher,
        project_id="robe-gmail-private",
        event_topic_id="communication-email-retrieved-v2",
        message_retriever=too_large_response,
        retrieval_mode="gmail_api",
    )

    event = service.handle(request)

    assert event["payload"]["body_text"] == ""
    assert event["payload"]["body_complete"] is False
    assert event["payload"]["partial_reason"] == "provider_response_limit"


def test_live_gmail_uses_shared_normalization_and_event_contract(monkeypatch, caplog) -> None:
    source_message_id = "actual_message_001"
    source_thread_id = "actual_thread_001"
    source_account_id = "opaque-account-id"
    private_body = "Sensitive live Gmail body."
    raw_message = {
        "id": source_message_id,
        "threadId": source_thread_id,
        "internalDate": "1772971200000",
        "payload": {
            "mimeType": "text/plain",
            "headers": [
                {"name": "From", "value": "Private Sender <private@example.test>"},
                {"name": "Subject", "value": "Private subject"},
            ],
            "body": {"data": base64.urlsafe_b64encode(private_body.encode()).decode().rstrip("=")},
        },
    }
    publisher = FakePublisher()
    request = RetrievalRequest(
        event_id="6d979cf0-5ef5-4db4-b06c-99b8d7ce80a4",
        occurred_at="2020-01-01T00:00:00Z",
        source="local-gmail-retrieval-cli",
        email_identity=EmailIdentity(
            provider="gmail",
            source_account_id=source_account_id,
            source_message_id=source_message_id,
            source_thread_id=source_thread_id,
        ),
        correlation_id="8d979cf0-5ef5-4db4-b06c-99b8d7ce80a4",
    )
    provider = TracerProvider()
    exporter = InMemorySpanExporter()
    provider.add_span_processor(SimpleSpanProcessor(exporter))
    monkeypatch.setattr(telemetry, "get_tracer", provider.get_tracer)
    service = EmailRetrievalService(
        publisher=publisher,
        project_id="robe-gmail-private",
        event_topic_id="communication-email-retrieved-v2",
        message_retriever=lambda received_request: (
            raw_message
            if received_request.email_identity.source_message_id == source_message_id
            else None
        ),
        retrieval_mode="gmail_api",
    )

    event = service.handle(request)

    assert event["occurred_at"] != request.occurred_at
    assert event["payload"]["received_at"] == "2026-03-08T12:00:00Z"
    assert event["payload"]["email_identity"] == {
        "provider": "gmail",
        "source_account_id": source_account_id,
        "source_message_id": source_message_id,
        "source_thread_id": source_thread_id,
    }
    assert event["payload"]["body_text"] == private_body
    assert event["payload"]["body_complete"] is True
    assert event["payload"]["partial_reason"] is None
    assert publisher.messages[0][0] == (
        "projects/robe-gmail-private/topics/communication-email-retrieved-v2"
    )

    schema = json.loads(
        (Path(__file__).parents[2] / "contracts/email-retrieved.v2.schema.json").read_text()
    )
    Draft202012Validator(schema, format_checker=FormatChecker()).validate(event)

    exported_telemetry = repr([(span.name, span.attributes) for span in exporter.get_finished_spans()])
    for private_value in (
        source_message_id,
        source_thread_id,
        source_account_id,
        private_body,
        "Private subject",
        "private@example.test",
    ):
        assert private_value not in exported_telemetry
        assert private_value not in caplog.text
    assert any(span.attributes.get("robe.retrieval.mode") == "gmail_api" for span in exporter.get_finished_spans())
    provider.shutdown()


def test_non_gmail_provider_is_rejected_without_publishing() -> None:
    publisher = FakePublisher()
    service = EmailRetrievalService(
        publisher=publisher,
        project_id="robe-local",
        event_topic_id="communication-email-retrieved",
    )
    request = decode_push_message(push_wrapper(request_event(provider="other")))

    try:
        service.handle(request)
    except ValueError as error:
        assert "only the Gmail provider" in str(error)
    else:
        raise AssertionError("An unsupported provider should be rejected.")

    assert publisher.messages == []
