from __future__ import annotations

import base64
import binascii
import json
import logging
from concurrent.futures import Future
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Callable, Literal, Protocol
from uuid import UUID, uuid4

from google.cloud import pubsub_v1
from opentelemetry.trace import SpanKind

from robe_svc_communication_email_gmail import telemetry
from robe_svc_communication_email_gmail.config import Settings
from robe_svc_communication_email_gmail.fixtures import get_synthetic_message
from robe_svc_communication_email_gmail.gmail_api import GmailApiResponseTooLarge
from robe_svc_communication_email_gmail.normalization import normalize_gmail_message

LOGGER = logging.getLogger(__name__)
EVENT_TYPE = "communication.email.retrieved"
REQUEST_TYPE = "communication.email.retrieval.requested"
CONTRACT_VERSION = "2"
REQUEST_CONTRACT_VERSION = "1"
SOURCE = "robe-svc-communication-email-gmail"
MAX_PROVIDER_RESPONSE_BYTES = 128 * 1024 * 1024
MAX_EVENT_BYTES = 8_000_000
MAX_BODY_BYTES = 1_000_000
INCOMPLETE_BODY_WARNINGS = {
    "external_body_unavailable": "external_body_unavailable",
    "invalid_body": "invalid_body",
    "invalid_body_charset_or_text": "invalid_body",
    "invalid_body_encoding": "invalid_body",
    "invalid_mime_part": "invalid_body",
    "invalid_mime_parts": "invalid_body",
    "invalid_payload": "invalid_body",
    "mime_structure_limit": "mime_structure_limit",
    "missing_body_mime_type": "invalid_body",
}


class InvalidMessage(ValueError):
    """A message that cannot be handled as a valid retrieval request."""


class PublishClient(Protocol):
    def publish(self, topic: str, data: bytes, **attributes: str) -> Future[str]: ...


@dataclass(frozen=True)
class EmailIdentity:
    provider: str
    source_account_id: str
    source_message_id: str
    source_thread_id: str | None

    def as_payload(self) -> dict[str, str]:
        identity = {
            "provider": self.provider,
            "source_account_id": self.source_account_id,
            "source_message_id": self.source_message_id,
        }
        if self.source_thread_id is not None:
            identity["source_thread_id"] = self.source_thread_id
        return identity


@dataclass(frozen=True)
class RetrievalRequest:
    event_id: str
    occurred_at: str
    source: str
    email_identity: EmailIdentity
    correlation_id: str


RetrievalMode = Literal["synthetic_fixture", "gmail_api"]
MessageRetriever = Callable[[RetrievalRequest], dict[str, Any]]


def decode_push_message(wrapper: Any) -> RetrievalRequest:
    if not isinstance(wrapper, dict) or not isinstance(wrapper.get("message"), dict):
        raise InvalidMessage("Missing Pub/Sub message wrapper.")
    encoded = wrapper["message"].get("data")
    if not isinstance(encoded, str):
        raise InvalidMessage("Missing Pub/Sub message data.")
    try:
        raw = encoded.encode("ascii")
        decoded = base64.b64decode(raw, validate=True)
        event = json.loads(decoded.decode("utf-8"))
    except (binascii.Error, UnicodeEncodeError, UnicodeDecodeError, ValueError) as error:
        raise InvalidMessage("Pub/Sub message data is not valid base64-encoded JSON.") from error
    if not isinstance(event, dict):
        raise InvalidMessage("Retrieval request must be a JSON object.")
    return validate_request(event)


def validate_request(event: dict[str, Any]) -> RetrievalRequest:
    required = ("event_id", "event_type", "contract_version", "occurred_at", "source", "payload")
    if any(field not in event for field in required):
        raise InvalidMessage("Retrieval request is missing a required envelope field.")
    if set(event) - {*required, "correlation_id", "causation_id"}:
        raise InvalidMessage("Retrieval request contains unsupported envelope fields.")
    try:
        event_id = str(UUID(event["event_id"]))
    except (AttributeError, TypeError, ValueError) as error:
        raise InvalidMessage("Retrieval request event_id must be a UUID.") from error
    if (
        event["event_type"] != REQUEST_TYPE
        or event["contract_version"] != REQUEST_CONTRACT_VERSION
    ):
        raise InvalidMessage("Unsupported retrieval request type or contract version.")
    if not isinstance(event["occurred_at"], str):
        raise InvalidMessage("Retrieval request occurred_at must be a timestamp.")
    try:
        from datetime import datetime

        occurred_at = datetime.fromisoformat(event["occurred_at"].replace("Z", "+00:00"))
    except ValueError as error:
        raise InvalidMessage("Retrieval request occurred_at must be an ISO 8601 timestamp.") from error
    if occurred_at.tzinfo is None or occurred_at.utcoffset() is None:
        raise InvalidMessage("Retrieval request occurred_at must include a timezone.")
    source = event["source"]
    if not isinstance(source, str) or not source.strip():
        raise InvalidMessage("Retrieval request source must be a non-empty string.")
    payload = event["payload"]
    if not isinstance(payload, dict):
        raise InvalidMessage("Retrieval request payload must be an object.")
    if set(payload) != {"email_identity"}:
        raise InvalidMessage("Retrieval request payload must contain email_identity.")
    identity = payload.get("email_identity")
    if not isinstance(identity, dict):
        raise InvalidMessage("Retrieval request email_identity must be an object.")
    required_identity_fields = {
        "provider",
        "source_account_id",
        "source_message_id",
    }
    if required_identity_fields - identity.keys():
        raise InvalidMessage("Retrieval request email_identity is missing required fields.")
    if identity.keys() - required_identity_fields - {"source_thread_id"}:
        raise InvalidMessage("Retrieval request email_identity contains unsupported fields.")
    provider = identity.get("provider")
    source_account_id = identity.get("source_account_id")
    source_message_id = identity.get("source_message_id")
    for field, value, max_length in (
        ("provider", provider, 64),
        ("source_account_id", source_account_id, 256),
        ("source_message_id", source_message_id, 256),
    ):
        if not isinstance(value, str) or not value.strip() or len(value) > max_length:
            raise InvalidMessage(f"Retrieval request email_identity.{field} is invalid.")
    source_thread_id = identity.get("source_thread_id")
    if "source_thread_id" in identity and (
        not isinstance(source_thread_id, str)
        or not source_thread_id.strip()
        or len(source_thread_id) > 256
    ):
        raise InvalidMessage(
            "Retrieval request email_identity.source_thread_id is invalid."
        )
    correlation_id = event.get("correlation_id", event_id)
    if (
        not isinstance(correlation_id, str)
        or not correlation_id.strip()
        or len(correlation_id) > 256
    ):
        raise InvalidMessage("Retrieval request correlation_id must be a non-empty string.")
    return RetrievalRequest(
        event_id=event_id,
        occurred_at=event["occurred_at"],
        source=source,
        email_identity=EmailIdentity(
            provider=provider,
            source_account_id=source_account_id,
            source_message_id=source_message_id,
            source_thread_id=source_thread_id,
        ),
        correlation_id=correlation_id,
    )


def build_retrieved_event(
    request: RetrievalRequest,
    normalized: dict[str, Any],
    *,
    occurred_at: str,
    body_text: str | None = None,
    partial_reason: str | None = None,
    validate_thread_identity: bool = True,
) -> dict[str, Any]:
    identity = request.email_identity
    if normalized.get("id") != identity.source_message_id:
        raise InvalidMessage("The retrieved message identity does not match the request.")
    if (
        validate_thread_identity
        and identity.source_thread_id is not None
        and normalized.get("threadId") is not None
        and normalized.get("threadId") != identity.source_thread_id
    ):
        raise InvalidMessage("The retrieved thread identity does not match the request.")
    sender = normalized["sender"]
    subject = normalized["subject"]
    if (
        not isinstance(sender, dict)
        or any(
            value is not None and (not isinstance(value, str) or len(value) > limit)
            for value, limit in (
                (sender.get("name"), 1024),
                (sender.get("address"), 320),
            )
        )
        or (subject is not None and (not isinstance(subject, str) or len(subject) > 4096))
    ):
        raise InvalidMessage("Normalized email metadata exceeds its v2 contract limit.")
    warnings = list(normalized["warnings"])
    resolved_partial_reason = partial_reason or next(
        (
            INCOMPLETE_BODY_WARNINGS[warning]
            for warning in warnings
            if warning in INCOMPLETE_BODY_WARNINGS
        ),
        None,
    )
    warnings = _bounded_warnings(warnings)
    complete_body = resolved_partial_reason is None
    return {
        "event_id": str(uuid4()),
        "event_type": EVENT_TYPE,
        "contract_version": CONTRACT_VERSION,
        "occurred_at": occurred_at,
        "source": SOURCE,
        "correlation_id": request.correlation_id,
        "causation_id": request.event_id,
        "payload": {
            "email_identity": identity.as_payload(),
            "sender": sender,
            "subject": subject,
            "received_at": normalized["receivedAt"],
            "body_text": normalized["body"] if body_text is None else body_text,
            "body_complete": complete_body,
            "partial_reason": resolved_partial_reason,
            "normalization_warnings": warnings,
        },
    }


def _bounded_warnings(warnings: list[str]) -> list[str]:
    unique = list(dict.fromkeys(warnings))
    if len(unique) <= 32:
        return unique
    return [*unique[:31], "warning_limit"]


def _serialized_json_size(value: Any, byte_limit: int) -> int:
    encoder = json.JSONEncoder(
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    )
    size = 0
    for chunk in encoder.iterencode(value):
        size += len(chunk.encode("utf-8", errors="strict"))
        if size > byte_limit:
            return size
    return size


class EmailRetrievalService:
    def __init__(
        self,
        *,
        publisher: PublishClient,
        project_id: str,
        event_topic_id: str,
        message_retriever: MessageRetriever | None = None,
        retrieval_mode: RetrievalMode = "synthetic_fixture",
    ) -> None:
        if (message_retriever is None) != (retrieval_mode == "synthetic_fixture"):
            raise ValueError("A message retriever must be supplied only for Gmail API mode.")
        self._publisher = publisher
        self._event_topic = f"projects/{project_id}/topics/{event_topic_id}"
        self._message_retriever = message_retriever or (
            lambda request: get_synthetic_message(request.email_identity.source_message_id)
        )
        self._retrieval_mode = retrieval_mode

    @classmethod
    def from_environment(cls) -> EmailRetrievalService:
        settings = Settings.from_environment()
        return cls(
            publisher=pubsub_v1.PublisherClient(),
            project_id=settings.project_id,
            event_topic_id=settings.event_topic_id,
        )

    def handle(self, request: RetrievalRequest) -> dict[str, Any]:
        if request.email_identity.provider != "gmail":
            raise InvalidMessage("Email retrieval supports only the Gmail provider.")
        provider_response_too_large = False
        try:
            with telemetry.get_tracer(__name__).start_as_current_span(
                "email.retrieve",
                attributes={"robe.retrieval.mode": self._retrieval_mode},
                record_exception=False,
            ):
                message = self._message_retriever(request)
        except GmailApiResponseTooLarge:
            provider_response_too_large = True
            message = None
        except ValueError as error:
            raise InvalidMessage(str(error)) from error
        retrieved_at = datetime.now(timezone.utc).isoformat(timespec="microseconds").replace(
            "+00:00", "Z"
        )
        if provider_response_too_large:
            response_size = MAX_PROVIDER_RESPONSE_BYTES + 1
        else:
            try:
                response_size = _serialized_json_size(message, MAX_PROVIDER_RESPONSE_BYTES)
            except (TypeError, ValueError, UnicodeEncodeError) as error:
                raise InvalidMessage("The provider response could not be serialized safely.") from error
        with telemetry.get_tracer(__name__).start_as_current_span(
            "email.normalize",
            record_exception=False,
        ):
            provider_response_too_large = response_size > MAX_PROVIDER_RESPONSE_BYTES
            normalized = (
                {
                    "id": request.email_identity.source_message_id,
                    "threadId": request.email_identity.source_thread_id,
                    "sender": {"name": None, "address": None},
                    "subject": None,
                    "receivedAt": None,
                    "body": "",
                    "warnings": ["provider_response_limit"],
                }
                if provider_response_too_large
                else normalize_gmail_message(message)
            )
        body = normalized["body"]
        if not isinstance(body, str):
            raise InvalidMessage("Normalized body must be text.")
        try:
            body_size = len(body.encode("utf-8", errors="strict"))
        except UnicodeEncodeError as error:
            raise InvalidMessage("Normalized body contains invalid Unicode.") from error
        partial_reason = (
            "provider_response_limit" if provider_response_too_large else None
        )
        body_override: str | None = None
        if body_size > MAX_BODY_BYTES:
            partial_reason = "body_limit"
            body_override = (
                body.encode("utf-8")[:MAX_BODY_BYTES].decode("utf-8", errors="ignore")
            )
            if "body_limit" not in normalized["warnings"]:
                normalized["warnings"].append("body_limit")
        event = build_retrieved_event(
            request,
            normalized,
            occurred_at=retrieved_at,
            body_text=body_override,
            partial_reason=partial_reason,
            validate_thread_identity=self._retrieval_mode == "gmail_api",
        )
        try:
            data = json.dumps(
                event, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode("utf-8", errors="strict")
        except (TypeError, ValueError, UnicodeEncodeError) as error:
            raise InvalidMessage("The retrieved event could not be serialized safely.") from error
        if len(data) > MAX_EVENT_BYTES:
            payload = event["payload"]
            payload["body_text"] = ""
            payload["body_complete"] = False
            payload["partial_reason"] = "event_size_limit"
            payload["normalization_warnings"] = _bounded_warnings(
                [*payload["normalization_warnings"], "event_size_limit"]
            )
            data = json.dumps(
                event, sort_keys=True, separators=(",", ":"), ensure_ascii=False
            ).encode("utf-8", errors="strict")
        if len(data) > MAX_EVENT_BYTES:
            raise InvalidMessage("Retrieved event metadata exceeds the 8,000,000-byte limit.")
        with telemetry.get_tracer(__name__).start_as_current_span(
            "messaging.publish",
            kind=SpanKind.PRODUCER,
            attributes={
                "messaging.system": "gcp_pubsub",
                "messaging.destination.name": self._event_topic.rsplit("/", 1)[-1],
                "messaging.operation.type": "publish",
                "event.type": EVENT_TYPE,
            },
            record_exception=False,
        ):
            self._publisher.publish(
                self._event_topic,
                data,
                event_id=event["event_id"],
                event_type=EVENT_TYPE,
                contract_version=CONTRACT_VERSION,
                source=SOURCE,
                **telemetry.inject_trace_context(),
            ).result(timeout=30)
        if self._retrieval_mode == "synthetic_fixture":
            LOGGER.info("Published synthetic email retrieval event_id=%s event_type=%s", event["event_id"], EVENT_TYPE)
        else:
            LOGGER.info("Published Gmail retrieval event event_type=%s mode=gmail_api", EVENT_TYPE)
        return event
