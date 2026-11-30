from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import httplib2
from google_auth_httplib2 import AuthorizedHttp
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from google.oauth2.credentials import Credentials

MAX_MESSAGES = 25
DEFAULT_MESSAGES = 5
_GMAIL_ID = re.compile(r"^[A-Za-z0-9_-]{1,256}$")
MAX_PROVIDER_RESPONSE_BYTES = 128 * 1024 * 1024


class _ProviderResponseTooLarge(Exception):
    pass


class _BoundedResponseHttp(httplib2.Http):
    def request(self, *args: Any, **kwargs: Any):
        response, content = super().request(*args, **kwargs)
        if len(content) > MAX_PROVIDER_RESPONSE_BYTES:
            raise _ProviderResponseTooLarge
        return response, content


class GmailApiError(RuntimeError):
    def __init__(self, code: str, status_code: int | None = None) -> None:
        self.code = code
        self.status_code = status_code
        message = f"Gmail API request failed ({code}"
        if status_code is not None:
            message += f", HTTP {status_code}"
        super().__init__(f"{message}).")


class GmailApiResponseTooLarge(GmailApiError):
    def __init__(self) -> None:
        super().__init__("gmail_api_response_limit")


@dataclass(frozen=True)
class GmailMessageReference:
    message_id: str
    thread_id: str | None


def validate_message_limit(limit: int) -> None:
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_MESSAGES:
        raise ValueError(f"Message limit must be an integer from 1 to {MAX_MESSAGES}.")


def _valid_gmail_id(value: Any) -> bool:
    return isinstance(value, str) and _GMAIL_ID.fullmatch(value) is not None


class GmailApiClient:
    def __init__(
        self,
        service: Any,
        save_credentials: Callable[[], None] | None = None,
    ) -> None:
        self._service = service
        self._save_credentials = save_credentials or (lambda: None)

    @classmethod
    def from_credentials(
        cls,
        credentials: Credentials,
        save_credentials: Callable[[], None] | None = None,
    ) -> GmailApiClient:
        service = build(
            "gmail",
            "v1",
            http=AuthorizedHttp(credentials, http=_BoundedResponseHttp(timeout=60)),
            cache_discovery=False,
        )
        return cls(service, save_credentials)

    def _execute(self, request: Any) -> Any:
        try:
            return request.execute()
        except _ProviderResponseTooLarge:
            raise GmailApiResponseTooLarge() from None
        except HttpError as error:
            status_code = getattr(error.resp, "status", None)
            raise GmailApiError("gmail_api_http_error", status_code) from None
        except (OSError, TimeoutError):
            raise GmailApiError("gmail_api_transport_error") from None
        finally:
            self._save_credentials()

    def list_inbox(self, limit: int = DEFAULT_MESSAGES) -> list[GmailMessageReference]:
        validate_message_limit(limit)
        response = self._execute(
            self._service.users()
            .messages()
            .list(
                userId="me",
                labelIds=["INBOX"],
                maxResults=limit,
                fields="messages(id,threadId),nextPageToken",
            )
        )
        if not isinstance(response, dict) or set(response) - {"messages", "nextPageToken"}:
            raise GmailApiError("invalid_gmail_list_response")
        messages = response.get("messages", [])
        if not isinstance(messages, list) or len(messages) > limit:
            raise GmailApiError("invalid_gmail_list_response")
        references: list[GmailMessageReference] = []
        seen: set[str] = set()
        for item in messages:
            if not isinstance(item, dict) or not _valid_gmail_id(item.get("id")):
                raise GmailApiError("invalid_gmail_list_response")
            message_id = item["id"]
            thread_id = item.get("threadId")
            if thread_id is not None and not _valid_gmail_id(thread_id):
                raise GmailApiError("invalid_gmail_list_response")
            if message_id in seen:
                raise GmailApiError("duplicate_gmail_message_id")
            seen.add(message_id)
            references.append(GmailMessageReference(message_id, thread_id))
        return references

    def get_message(
        self,
        message_id: str,
        expected_thread_id: str | None = None,
    ) -> dict[str, Any]:
        if not _valid_gmail_id(message_id):
            raise GmailApiError("invalid_gmail_message_id")
        response = self._execute(
            self._service.users()
            .messages()
            .get(
                userId="me",
                id=message_id,
                format="full",
                fields="id,threadId,internalDate,payload",
            )
        )
        if (
            not isinstance(response, dict)
            or response.get("id") != message_id
            or not isinstance(response.get("payload"), dict)
            or (
                expected_thread_id is not None
                and response.get("threadId") != expected_thread_id
            )
        ):
            raise GmailApiError("invalid_gmail_message_response")
        return response
