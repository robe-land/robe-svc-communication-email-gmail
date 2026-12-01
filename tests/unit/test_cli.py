from __future__ import annotations

import json
from concurrent.futures import Future
from types import SimpleNamespace

import pytest
from google.api_core.exceptions import NotFound

from robe_svc_communication_email_gmail import cli
from robe_svc_communication_email_gmail.gmail_api import GmailApiError, GmailMessageReference


class FakeGmail:
    def __init__(self, *, failure: Exception | None = None) -> None:
        self.failure = failure
        self.requested: list[tuple[str, str | None]] = []

    def list_inbox(self, limit: int) -> list[GmailMessageReference]:
        assert limit == 2
        return [
            GmailMessageReference("live_message_1", "live_thread_1"),
            GmailMessageReference("live_message_2", "live_thread_2"),
        ]

    def get_message(self, message_id: str, thread_id: str | None) -> dict:
        self.requested.append((message_id, thread_id))
        if self.failure:
            raise self.failure
        return {
            "id": message_id,
            "threadId": thread_id,
            "internalDate": "1772971200000",
            "payload": {
                "mimeType": "text/plain",
                "headers": [
                    {"name": "From", "value": "Private Sender <private@example.test>"},
                    {"name": "Subject", "value": "Private subject"},
                ],
                "body": {"data": "U2Vuc2l0aXZlIGJvZHk"},
            },
        }


class FakePublisher:
    def __init__(self) -> None:
        self.topics: list[str] = []
        self.messages: list[tuple[str, bytes, dict[str, str]]] = []

    def topic_path(self, project_id: str, topic_id: str) -> str:
        return f"projects/{project_id}/topics/{topic_id}"

    def get_topic(self, *, request, **_):
        self.topics.append(request["topic"])
        return SimpleNamespace(name=request["topic"])

    def publish(self, topic: str, data: bytes, **attributes: str) -> Future[str]:
        self.messages.append((topic, data, attributes))
        future: Future[str] = Future()
        future.set_result(f"message-{len(self.messages)}")
        return future


def test_live_retrieval_publishes_to_private_project_without_returning_email_content() -> None:
    gmail = FakeGmail()
    publisher = FakePublisher()

    summary = cli.run_live_retrieval(
        gmail=gmail,
        publisher=publisher,
        source_account_id="opaque-account",
        limit=2,
    )

    assert summary["status"] == "complete"
    assert summary["discovered"] == summary["published"] == 2
    assert gmail.requested == [
        ("live_message_1", "live_thread_1"),
        ("live_message_2", "live_thread_2"),
    ]
    assert publisher.topics == [
        "projects/robe-gmail-private/topics/communication-email-retrieved"
    ]
    assert len(publisher.messages) == 2
    for topic, data, _ in publisher.messages:
        assert topic.startswith("projects/robe-gmail-private/")
        event = json.loads(data)
        assert event["event_type"] == "communication.email.retrieved"
        assert event["payload"]["body_text"] == "Sensitive body"
    assert "Sensitive body" not in json.dumps(summary)
    assert "private@example.test" not in json.dumps(summary)
    assert "live_message_1" not in json.dumps(summary)


def test_live_retrieval_summarizes_failures_without_message_details() -> None:
    gmail = FakeGmail(failure=GmailApiError("gmail_api_http_error", 403))
    publisher = FakePublisher()

    summary = cli.run_live_retrieval(
        gmail=gmail,
        publisher=publisher,
        source_account_id="opaque-account",
        limit=2,
    )

    assert summary["status"] == "completed_with_errors"
    assert summary["discovered"] == 2
    assert summary["published"] == 0
    assert summary["failure_codes"] == {"gmail_api_http_error": 2}
    assert publisher.messages == []
    assert "live_message_1" not in json.dumps(summary)


@pytest.mark.parametrize("host", ["pubsub:8085", "example.test:8085", "127.0.0.1:8086"])
def test_live_cli_rejects_non_workbench_loopback_emulator_targets(monkeypatch, host) -> None:
    monkeypatch.setenv("PUBSUB_EMULATOR_HOST", host)

    with pytest.raises(RuntimeError, match="local Pub/Sub emulator"):
        cli._require_local_emulator()


def test_live_cli_uses_host_loopback_emulator_by_default(monkeypatch) -> None:
    monkeypatch.delenv("PUBSUB_EMULATOR_HOST", raising=False)

    assert cli._require_local_emulator() == "127.0.0.1:8085"
    assert cli.LIVE_PROJECT_ID != "robe-local"


def test_live_topic_is_created_only_in_the_private_emulator_project() -> None:
    class MissingTopicPublisher(FakePublisher):
        def get_topic(self, *, request, **_):
            raise NotFound("topic missing")

        def create_topic(self, *, request, **_):
            self.topics.append(request["name"])
            return SimpleNamespace(name=request["name"])

    publisher = MissingTopicPublisher()

    topic = cli._ensure_live_topic(publisher)

    assert topic == "projects/robe-gmail-private/topics/communication-email-retrieved"
    assert publisher.topics == [topic]


def test_live_cli_startup_errors_do_not_echo_exception_details(monkeypatch, caplog, capsys) -> None:
    monkeypatch.delenv("PUBSUB_EMULATOR_HOST", raising=False)

    def fail_to_load_credentials():
        raise RuntimeError("Sensitive email content")

    monkeypatch.setattr(cli, "load_credentials", fail_to_load_credentials)

    assert cli.main(["retrieve-inbox"]) == 1

    output = capsys.readouterr()
    diagnostics = output.out + output.err + caplog.text
    assert "Sensitive email content" not in diagnostics
    assert "RuntimeError" in diagnostics
