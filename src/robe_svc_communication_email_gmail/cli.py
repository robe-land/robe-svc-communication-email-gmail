from __future__ import annotations

import argparse
import json
import logging
import os
import stat
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from google.api_core.exceptions import AlreadyExists, GoogleAPICallError, NotFound
from google.cloud import pubsub_v1

from robe_svc_communication_email_gmail.credentials import (
    CredentialError,
    authorize,
    load_credentials,
    revoke,
    _store,
)
from robe_svc_communication_email_gmail.gmail_api import (
    DEFAULT_MESSAGES,
    MAX_MESSAGES,
    GmailApiClient,
    GmailApiError,
    validate_message_limit,
)
from robe_svc_communication_email_gmail.service import (
    EmailIdentity,
    EmailRetrievalService,
    InvalidMessage,
    RetrievalRequest,
)

LOGGER = logging.getLogger(__name__)
LIVE_PROJECT_ID = "robe-gmail-private"
LIVE_EVENT_TOPIC_ID = "communication-email-retrieved-v2"
LIVE_SOURCE = "robe-svc-communication-email-gmail-live-cli"


def _limit_argument(value: str) -> int:
    try:
        limit = int(value)
        validate_message_limit(limit)
        return limit
    except ValueError as error:
        raise argparse.ArgumentTypeError(str(error)) from error


def _require_local_emulator() -> str:
    host = os.environ.get("PUBSUB_EMULATOR_HOST")
    runtime_directory = os.environ.get("XDG_RUNTIME_DIR")
    if not host or not runtime_directory:
        raise RuntimeError(
            "The live CLI requires the user-only Pub/Sub socket in XDG_RUNTIME_DIR."
        )
    try:
        parsed = urlsplit(host)
    except ValueError as error:
        raise RuntimeError(
            "The live CLI requires the user-only Pub/Sub socket in XDG_RUNTIME_DIR."
        ) from error
    socket_directory = Path(runtime_directory) / "robe-email-gmail"
    socket_path = socket_directory / "robe-email-gmail-pubsub.sock"
    if (
        parsed.scheme != "unix"
        or parsed.netloc
        or parsed.path != str(socket_path)
        or parsed.query
        or parsed.fragment
    ):
        raise RuntimeError(
            "The live CLI requires the user-only Pub/Sub socket in XDG_RUNTIME_DIR."
        )
    try:
        runtime_info = Path(runtime_directory).stat()
        socket_directory_info = socket_directory.lstat()
        socket_info = socket_path.lstat()
    except OSError as error:
        raise RuntimeError(
            "The user-only Pub/Sub socket is unavailable."
        ) from error
    if (
        runtime_info.st_uid != os.getuid()
        or stat.S_IMODE(runtime_info.st_mode) != 0o700
        or not stat.S_ISDIR(socket_directory_info.st_mode)
        or socket_directory_info.st_uid != os.getuid()
        or stat.S_IMODE(socket_directory_info.st_mode) != 0o700
        or not stat.S_ISSOCK(socket_info.st_mode)
        or socket_info.st_uid != os.getuid()
        or stat.S_IMODE(socket_info.st_mode) != 0o600
    ):
        raise RuntimeError(
            "The user-only Pub/Sub socket has unsafe ownership or permissions."
        )
    os.environ["PUBSUB_EMULATOR_HOST"] = host
    return host


def _ensure_live_topic(publisher: pubsub_v1.PublisherClient) -> str:
    topic = publisher.topic_path(LIVE_PROJECT_ID, LIVE_EVENT_TOPIC_ID)
    try:
        publisher.get_topic(request={"topic": topic}, retry=None, timeout=3)
    except NotFound:
        try:
            publisher.create_topic(request={"name": topic}, retry=None, timeout=3)
        except AlreadyExists:
            publisher.get_topic(request={"topic": topic}, retry=None, timeout=3)
    return topic


def run_live_retrieval(
    *,
    gmail: GmailApiClient,
    publisher: pubsub_v1.PublisherClient,
    source_account_id: str,
    limit: int = DEFAULT_MESSAGES,
) -> dict[str, object]:
    validate_message_limit(limit)
    references = gmail.list_inbox(limit)
    topic = _ensure_live_topic(publisher)
    run_id = str(uuid4())
    service = EmailRetrievalService(
        publisher=publisher,
        project_id=LIVE_PROJECT_ID,
        event_topic_id=LIVE_EVENT_TOPIC_ID,
        retrieval_mode="gmail_api",
        message_retriever=lambda request: gmail.get_message(
            request.email_identity.source_message_id,
            request.email_identity.source_thread_id,
        ),
    )
    failures: Counter[str] = Counter()
    published = 0
    for reference in references:
        request = RetrievalRequest(
            event_id=str(uuid4()),
            occurred_at=datetime.now(timezone.utc).isoformat().replace("+00:00", "Z"),
            source=LIVE_SOURCE,
            email_identity=EmailIdentity(
                provider="gmail",
                source_account_id=source_account_id,
                source_message_id=reference.message_id,
                source_thread_id=reference.thread_id,
            ),
            correlation_id=run_id,
        )
        try:
            service.handle(request)
        except GmailApiError as error:
            failures[error.code] += 1
        except InvalidMessage:
            failures["invalid_gmail_message"] += 1
        except (GoogleAPICallError, OSError, TimeoutError):
            failures["pubsub_publish_error"] += 1
        else:
            published += 1
    return {
        "status": "complete" if not failures else "completed_with_errors",
        "run_id": run_id,
        "project_id": LIVE_PROJECT_ID,
        "topic": topic,
        "discovered": len(references),
        "published": published,
        "failed": sum(failures.values()),
        "failure_codes": dict(sorted(failures.items())),
    }


def _authorize_command(client_secrets: Path) -> int:
    authorize(client_secrets)
    print(json.dumps({"status": "authorized", "scope": "gmail.readonly"}))
    return 0


def _retrieve_command(limit: int) -> int:
    _require_local_emulator()
    credentials, source_account_id = load_credentials()

    def save_refreshed_credentials() -> None:
        _store(credentials, source_account_id)

    gmail = GmailApiClient.from_credentials(credentials, save_refreshed_credentials)
    publisher = pubsub_v1.PublisherClient()
    try:
        summary = run_live_retrieval(
            gmail=gmail,
            publisher=publisher,
            source_account_id=source_account_id,
            limit=limit,
        )
    finally:
        publisher.transport.close()
    print(json.dumps(summary, sort_keys=True))
    return 0 if summary["status"] == "complete" else 1


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="robe-email-gmail")
    commands = parser.add_subparsers(dest="command", required=True)

    authorization = commands.add_parser(
        "authorize",
        help="authorize one Gmail account using the OS keyring",
    )
    authorization.add_argument(
        "--client-secrets",
        type=Path,
        required=True,
        help="path to the downloaded Google Desktop OAuth client JSON",
    )

    retrieval = commands.add_parser(
        "retrieve-inbox",
        help=f"manually retrieve up to {MAX_MESSAGES} inbox messages",
    )
    retrieval.add_argument(
        "--limit",
        type=_limit_argument,
        default=DEFAULT_MESSAGES,
        help=f"maximum messages to retrieve (1-{MAX_MESSAGES}; default {DEFAULT_MESSAGES})",
    )
    commands.add_parser("revoke", help="revoke Gmail OAuth and remove its keyring entry")
    return parser


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    args = _parser().parse_args(argv)
    try:
        if args.command == "authorize":
            return _authorize_command(args.client_secrets)
        if args.command == "retrieve-inbox":
            return _retrieve_command(args.limit)
        if args.command == "revoke":
            revoke()
            print(json.dumps({"status": "revoked"}))
            return 0
    except CredentialError as error:
        print(json.dumps({"status": "error", "error": str(error)}), file=sys.stderr)
        return 2
    except GmailApiError as error:
        print(json.dumps({"status": "error", "error_code": error.code}), file=sys.stderr)
        return 1
    except (GoogleAPICallError, RuntimeError) as error:
        LOGGER.error("Live Gmail retrieval could not start (%s).", type(error).__name__)
        print(json.dumps({"status": "error", "error_code": "live_retrieval_unavailable"}), file=sys.stderr)
        return 1
    raise RuntimeError("Unreachable command dispatch.")


if __name__ == "__main__":
    raise SystemExit(main())
