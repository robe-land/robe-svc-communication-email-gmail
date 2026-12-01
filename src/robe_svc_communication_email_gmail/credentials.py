from __future__ import annotations

import json
import logging
from pathlib import Path
from typing import Any
from uuid import uuid4

import keyring
from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from keyring.errors import KeyringError

LOGGER = logging.getLogger(__name__)
GMAIL_READONLY_SCOPE = "https://www.googleapis.com/auth/gmail.readonly"
KEYRING_SERVICE = "robe-svc-communication-email-gmail"
KEYRING_ACCOUNT = "personal-gmail"


class CredentialError(RuntimeError):
    """OAuth credentials are unavailable or cannot be used safely."""


def _keyring_backend() -> None:
    try:
        backend = keyring.get_keyring()
        priority = backend.priority
    except (KeyringError, RuntimeError) as error:
        raise CredentialError("A usable operating-system keyring is unavailable.") from error
    if not isinstance(priority, (int, float)) or priority <= 0:
        raise CredentialError("A usable operating-system keyring is unavailable.")


def _store(credentials: Credentials, source_account_id: str) -> None:
    _keyring_backend()
    try:
        credential_data = json.loads(credentials.to_json())
        keyring.set_password(
            KEYRING_SERVICE,
            KEYRING_ACCOUNT,
            json.dumps(
                {"credentials": credential_data, "source_account_id": source_account_id},
                separators=(",", ":"),
            ),
        )
    except (KeyringError, TypeError, ValueError) as error:
        raise CredentialError("Could not save OAuth credentials to the operating-system keyring.") from error


def _load_record() -> tuple[Credentials, str] | None:
    _keyring_backend()
    try:
        raw = keyring.get_password(KEYRING_SERVICE, KEYRING_ACCOUNT)
    except KeyringError as error:
        raise CredentialError("Could not read OAuth credentials from the operating-system keyring.") from error
    if raw is None:
        return None
    try:
        record: Any = json.loads(raw)
        credential_data = record["credentials"]
        source_account_id = record["source_account_id"]
        if not isinstance(credential_data, dict) or not isinstance(source_account_id, str):
            raise ValueError
        credentials = Credentials.from_authorized_user_info(
            credential_data,
            scopes=[GMAIL_READONLY_SCOPE],
        )
    except (KeyError, TypeError, ValueError, json.JSONDecodeError) as error:
        raise CredentialError("Stored Gmail credentials are invalid; authorize again.") from error
    if not credentials.refresh_token:
        raise CredentialError("Stored Gmail credentials cannot be refreshed; authorize again.")
    if credentials.scopes and set(credentials.scopes) != {GMAIL_READONLY_SCOPE}:
        raise CredentialError("Stored Gmail credentials contain unexpected OAuth scopes.")
    return credentials, source_account_id


def authorize(client_secrets: Path) -> None:
    _keyring_backend()
    if not client_secrets.is_file():
        raise CredentialError("The OAuth desktop-client JSON file was not found.")
    if _load_record() is not None:
        raise CredentialError("Gmail is already authorized; revoke the current authorization first.")

    try:
        flow = InstalledAppFlow.from_client_secrets_file(
            str(client_secrets),
            scopes=[GMAIL_READONLY_SCOPE],
            autogenerate_code_verifier=True,
        )
        credentials = flow.run_local_server(
            host="127.0.0.1",
            port=0,
            open_browser=True,
            access_type="offline",
            prompt="consent",
        )
    except (OSError, ValueError, RefreshError) as error:
        raise CredentialError("Google OAuth authorization failed.") from error

    granted_scopes = set(credentials.granted_scopes or credentials.scopes or ())
    if (
        not credentials.refresh_token
        or GMAIL_READONLY_SCOPE not in granted_scopes
        or granted_scopes - {GMAIL_READONLY_SCOPE}
    ):
        raise CredentialError("Google did not grant exactly the required Gmail read-only scope.")
    _store(credentials, str(uuid4()))
    LOGGER.info("Gmail read-only OAuth authorization saved in the operating-system keyring.")


def load_credentials() -> tuple[Credentials, str]:
    record = _load_record()
    if record is None:
        raise CredentialError("Gmail is not authorized; run the authorize command first.")
    credentials, source_account_id = record
    if credentials.valid:
        return credentials, source_account_id
    if not credentials.expired:
        raise CredentialError("Stored Gmail credentials are not valid; authorize again.")
    try:
        credentials.refresh(Request())
    except (RefreshError, OSError) as error:
        raise CredentialError("Gmail authorization expired or was revoked; authorize again.") from error
    _store(credentials, source_account_id)
    return credentials, source_account_id


def revoke() -> None:
    record = _load_record()
    if record is None:
        LOGGER.info("No Gmail OAuth authorization is stored.")
        return
    credentials, _ = record
    try:
        credentials.revoke(Request())
    except (RefreshError, OSError) as error:
        raise CredentialError("Google could not revoke the Gmail authorization.") from error
    try:
        keyring.delete_password(KEYRING_SERVICE, KEYRING_ACCOUNT)
    except KeyringError as error:
        raise CredentialError("Google authorization was revoked, but local keyring cleanup failed.") from error
    LOGGER.info("Gmail OAuth authorization was revoked and removed from the operating-system keyring.")
