from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest
from google.oauth2.credentials import Credentials

from robe_svc_communication_email_gmail import credentials as credentials_module
from robe_svc_communication_email_gmail.credentials import (
    CredentialError,
    GMAIL_READONLY_SCOPE,
    KEYRING_ACCOUNT,
    KEYRING_SERVICE,
    authorize,
    load_credentials,
)


class FakeKeyring:
    priority = 1

    def __init__(self) -> None:
        self.values: dict[tuple[str, str], str] = {}

    def get_password(self, service: str, account: str) -> str | None:
        return self.values.get((service, account))

    def set_password(self, service: str, account: str, value: str) -> None:
        self.values[(service, account)] = value

    def delete_password(self, service: str, account: str) -> None:
        del self.values[(service, account)]


def valid_credentials() -> Credentials:
    credentials = Credentials(
        token="access-token",
        refresh_token="refresh-token",
        token_uri="https://oauth2.googleapis.com/token",
        client_id="desktop-client",
        client_secret="desktop-client-secret",
        scopes=[GMAIL_READONLY_SCOPE],
    )
    credentials.expiry = datetime.now(timezone.utc) + timedelta(hours=1)
    return credentials


def install_fake_keyring(monkeypatch) -> FakeKeyring:
    backend = FakeKeyring()
    monkeypatch.setattr(credentials_module.keyring, "get_keyring", lambda: backend)
    monkeypatch.setattr(credentials_module.keyring, "get_password", backend.get_password)
    monkeypatch.setattr(credentials_module.keyring, "set_password", backend.set_password)
    monkeypatch.setattr(credentials_module.keyring, "delete_password", backend.delete_password)
    return backend


def test_credentials_and_opaque_account_id_round_trip_only_through_keyring(monkeypatch) -> None:
    backend = install_fake_keyring(monkeypatch)
    credentials_module._store(valid_credentials(), "opaque-account")

    loaded, account_id = load_credentials()

    assert account_id == "opaque-account"
    assert loaded.refresh_token == "refresh-token"
    assert set(loaded.scopes or []) == {GMAIL_READONLY_SCOPE}
    assert set(backend.values) == {(KEYRING_SERVICE, KEYRING_ACCOUNT)}
    assert "refresh-token" not in repr(backend.values.keys())


def test_credentials_fail_closed_when_keyring_is_unavailable(monkeypatch) -> None:
    monkeypatch.setattr(
        credentials_module.keyring,
        "get_keyring",
        lambda: type("NoKeyring", (), {"priority": 0})(),
    )

    with pytest.raises(CredentialError, match="keyring is unavailable"):
        load_credentials()


def test_authorization_requests_pkce_offline_and_only_gmail_readonly(monkeypatch, tmp_path) -> None:
    backend = install_fake_keyring(monkeypatch)
    client_secrets = tmp_path / "desktop-client.json"
    client_secrets.write_text("{}", encoding="utf-8")
    calls = {}

    class FakeFlow:
        @classmethod
        def from_client_secrets_file(cls, path, *, scopes, autogenerate_code_verifier):
            calls["client_secrets"] = path
            calls["scopes"] = scopes
            calls["pkce"] = autogenerate_code_verifier
            return cls()

        def run_local_server(self, **kwargs):
            calls["oauth"] = kwargs
            credentials = valid_credentials()
            credentials._granted_scopes = [GMAIL_READONLY_SCOPE]
            return credentials

    monkeypatch.setattr(credentials_module, "InstalledAppFlow", FakeFlow)

    authorize(client_secrets)

    record = json.loads(backend.values[(KEYRING_SERVICE, KEYRING_ACCOUNT)])
    assert calls["client_secrets"] == str(client_secrets)
    assert calls["scopes"] == [GMAIL_READONLY_SCOPE]
    assert calls["pkce"] is True
    assert calls["oauth"] == {
        "host": "127.0.0.1",
        "port": 0,
        "open_browser": True,
        "access_type": "offline",
        "prompt": "consent",
    }
    assert record["source_account_id"]
    assert record["credentials"]["refresh_token"] == "refresh-token"


def test_authorization_rejects_additional_granted_scopes(monkeypatch, tmp_path) -> None:
    install_fake_keyring(monkeypatch)
    client_secrets = tmp_path / "desktop-client.json"
    client_secrets.write_text("{}", encoding="utf-8")

    class FakeFlow:
        @classmethod
        def from_client_secrets_file(cls, *_args, **_kwargs):
            return cls()

        def run_local_server(self, **_kwargs):
            credentials = valid_credentials()
            credentials._granted_scopes = [GMAIL_READONLY_SCOPE, "https://mail.google.com/"]
            return credentials

    monkeypatch.setattr(credentials_module, "InstalledAppFlow", FakeFlow)

    with pytest.raises(CredentialError, match="exactly the required"):
        authorize(client_secrets)
