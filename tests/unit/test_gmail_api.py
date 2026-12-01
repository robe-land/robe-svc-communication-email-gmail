from __future__ import annotations

from types import SimpleNamespace

import pytest
from googleapiclient.errors import HttpError

from robe_svc_communication_email_gmail.gmail_api import (
    GmailApiClient,
    GmailApiError,
    GmailMessageReference,
    validate_message_limit,
)


class FakeRequest:
    def __init__(self, response=None, error=None) -> None:
        self.response = response
        self.error = error

    def execute(self):
        if self.error:
            raise self.error
        return self.response


class FakeMessages:
    def __init__(self, list_response=None, get_response=None, error=None) -> None:
        self.list_response = list_response
        self.get_response = get_response
        self.error = error
        self.list_args = None
        self.get_args = None

    def list(self, **kwargs):
        self.list_args = kwargs
        return FakeRequest(self.list_response, self.error)

    def get(self, **kwargs):
        self.get_args = kwargs
        return FakeRequest(self.get_response, self.error)


class FakeService:
    def __init__(self, messages: FakeMessages) -> None:
        self._messages = messages

    def users(self):
        return self

    def messages(self):
        return self._messages


def test_list_inbox_requests_only_bounded_inbox_ids_and_does_not_paginate() -> None:
    messages = FakeMessages(
        list_response={
            "messages": [{"id": "message_1", "threadId": "thread_1"}],
            "nextPageToken": "next-page",
        }
    )
    saved_credentials = []
    gmail = GmailApiClient(FakeService(messages), lambda: saved_credentials.append(True))

    result = gmail.list_inbox(5)

    assert result == [GmailMessageReference("message_1", "thread_1")]
    assert messages.list_args == {
        "userId": "me",
        "labelIds": ["INBOX"],
        "maxResults": 5,
        "fields": "messages(id,threadId),nextPageToken",
    }
    assert saved_credentials == [True]


@pytest.mark.parametrize("limit", [0, 26, -1, 1.5, True, "5"])
def test_message_limit_rejects_invalid_values(limit) -> None:
    with pytest.raises(ValueError):
        validate_message_limit(limit)


@pytest.mark.parametrize(
    "response",
    [
        None,
        {"messages": "invalid"},
        {"messages": [{"id": "../message"}]},
        {"messages": [{"id": "duplicate"}, {"id": "duplicate"}]},
        {"messages": [{"id": "message", "threadId": "../thread"}]},
        {"messages": [{"id": f"message-{index}"} for index in range(3)]},
        {"messages": [], "unexpected": True},
    ],
)
def test_list_inbox_rejects_malformed_or_oversized_results(response) -> None:
    gmail = GmailApiClient(FakeService(FakeMessages(list_response=response)))

    with pytest.raises(GmailApiError):
        gmail.list_inbox(2)


def test_get_message_requests_full_format_and_checks_returned_identity() -> None:
    response = {
        "id": "message_1",
        "threadId": "thread_1",
        "internalDate": "1772971200000",
        "payload": {"mimeType": "text/plain", "body": {"data": "SGVsbG8"}},
    }
    messages = FakeMessages(get_response=response)
    gmail = GmailApiClient(FakeService(messages))

    assert gmail.get_message("message_1", "thread_1") is response
    assert messages.get_args == {
        "userId": "me",
        "id": "message_1",
        "format": "full",
        "fields": "id,threadId,internalDate,payload",
    }


@pytest.mark.parametrize(
    ("message_id", "thread_id", "response"),
    [
        ("requested", "thread_1", {"id": "other", "payload": {}}),
        ("requested", "thread_1", {"id": "requested", "threadId": "other", "payload": {}}),
        ("requested", None, {"id": "requested", "payload": []}),
    ],
)
def test_get_message_rejects_mismatched_or_malformed_responses(message_id, thread_id, response) -> None:
    gmail = GmailApiClient(FakeService(FakeMessages(get_response=response)))

    with pytest.raises(GmailApiError, match="invalid_gmail_message_response"):
        gmail.get_message(message_id, thread_id)


def test_gmail_http_error_is_sanitized() -> None:
    response = SimpleNamespace(status=403, reason="Forbidden")
    error = HttpError(response, b"private message content")
    gmail = GmailApiClient(FakeService(FakeMessages(error=error)))

    with pytest.raises(GmailApiError) as raised:
        gmail.list_inbox(1)

    assert raised.value.code == "gmail_api_http_error"
    assert raised.value.status_code == 403
    assert "private message content" not in str(raised.value)
