from __future__ import annotations

from unittest.mock import Mock

import pytest
from google.api_core.exceptions import AlreadyExists
from google.cloud import pubsub_v1

from robe_svc_communication_email_gmail.provision_resources import (
    ACK_DEADLINE_SECONDS,
    MAX_DELIVERY_ATTEMPTS,
    MAX_RETRY_BACKOFF_SECONDS,
    MIN_RETRY_BACKOFF_SECONDS,
    _ensure_request_subscription,
)


def existing_subscription() -> pubsub_v1.types.Subscription:
    return pubsub_v1.types.Subscription(
        topic="projects/test/topics/requests",
        push_config={"push_endpoint": "http://service/push"},
        ack_deadline_seconds=ACK_DEADLINE_SECONDS,
        retry_policy={
            "minimum_backoff": {"seconds": MIN_RETRY_BACKOFF_SECONDS},
            "maximum_backoff": {"seconds": MAX_RETRY_BACKOFF_SECONDS},
        },
        dead_letter_policy={
            "dead_letter_topic": "projects/test/topics/dead-letter",
            "max_delivery_attempts": MAX_DELIVERY_ATTEMPTS,
        },
    )


def ensure_existing(subscription: pubsub_v1.types.Subscription) -> None:
    subscriber = Mock()
    subscriber.create_subscription.side_effect = AlreadyExists("already exists")
    subscriber.get_subscription.return_value = subscription

    _ensure_request_subscription(
        subscriber,
        subscription="projects/test/subscriptions/requests",
        topic="projects/test/topics/requests",
        dead_letter_topic="projects/test/topics/dead-letter",
        push_endpoint="http://service/push",
    )


def test_existing_subscription_with_declared_reliability_settings_is_accepted() -> None:
    ensure_existing(existing_subscription())


@pytest.mark.parametrize(
    ("field", "value", "error"),
    [
        ("ack_deadline_seconds", 31, "acknowledgment deadline"),
        ("minimum_backoff.seconds", 11, "minimum retry backoff"),
        ("minimum_backoff.nanos", 1, "minimum retry backoff"),
        ("maximum_backoff.seconds", 601, "maximum retry backoff"),
        ("maximum_backoff.nanos", 1, "maximum retry backoff"),
    ],
)
def test_existing_subscription_with_different_reliability_settings_is_rejected(
    field: str, value: int, error: str
) -> None:
    subscription = existing_subscription()
    if field == "ack_deadline_seconds":
        subscription.ack_deadline_seconds = value
    else:
        duration_name, value_name = field.split(".")
        retry_policy = pubsub_v1.types.Subscription.pb(subscription).retry_policy
        setattr(getattr(retry_policy, duration_name), value_name, value)

    with pytest.raises(RuntimeError, match=error):
        ensure_existing(subscription)
