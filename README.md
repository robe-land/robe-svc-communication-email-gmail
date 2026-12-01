# Robe Service: Communication Email Gmail

[![License](https://img.shields.io/github/license/robe-land/robe-svc-communication-email-gmail)](LICENSE)
[![CI](https://github.com/robe-land/robe-svc-communication-email-gmail/actions/workflows/ci.yml/badge.svg)](https://github.com/robe-land/robe-svc-communication-email-gmail/actions/workflows/ci.yml)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12%2B-blue)](pyproject.toml)
[![Top language](https://img.shields.io/github/languages/top/robe-land/robe-svc-communication-email-gmail)](https://github.com/robe-land/robe-svc-communication-email-gmail)
[![Language count](https://img.shields.io/github/languages/count/robe-land/robe-svc-communication-email-gmail)](https://github.com/robe-land/robe-svc-communication-email-gmail)
[![Last commit](https://img.shields.io/github/last-commit/robe-land/robe-svc-communication-email-gmail)](https://github.com/robe-land/robe-svc-communication-email-gmail/commits/develop)

This independently deployable service receives synthetic email retrieval
requests and publishes normalized email retrieval events. A separate,
manually invoked host CLI can also retrieve a bounded set of real Gmail inbox
messages with read-only OAuth and publish them to an isolated local emulator
project. The synthetic service container never receives Gmail credentials.

> Maintained by [Robe Land](https://github.com/robe-land).
>
> Original work is licensed under [LICENSE](LICENSE). Third-party
> materials retain their applicable licenses and copyright notices; see
> the notices accompanying those materials and the repository's
> third-party attribution index, where applicable.

## Development

Create a Python virtual environment and install the test extra:

```sh
python3 -m venv .venv
. .venv/bin/activate
pip install -e '.[test]'
```

Run local verification with `./scripts/verify`. This checks source compilation
and the unit suite; the end-to-end test is a separate, explicitly invoked
local integration check.

## Repository composition and ownership

This repository is independently deployable and has no runtime dependency on
the Platform source tree or Mailflow. It connects to the Platform-owned
`robe-event-platform-dev` Docker network and reaches the Pub/Sub emulator at
`pubsub:8085`. The Platform's base `compose.yaml` contains only the emulator;
its demo publisher and Item/Audit consumers remain in the separate demo
composition.

The service also exposes `/.well-known/robe-service.json` for the local
Workbench. This implements the Platform-owned
[descriptor contract](https://github.com/robe-land/robe-platform-event/blob/develop/docs/contracts/workbench-service-descriptor.v1.schema.json)
using the service's existing Pub/Sub configuration. Its topic and
subscription relationships are declarations, not confirmation of live
resources; the Workbench discovers emulator resources and checks `/healthz`
separately. The health endpoint establishes HTTP liveness only.
Its optional synthetic template advertises the retrieval-request topic,
returns a fresh request with unique synthetic account, message, and thread
identifiers, and exposes the service-owned input schema from the installed
contract. It also declares the retrieved-email output topic and event type
for benchmark correlation. Each generated message identity resolves to the same fixed synthetic
fixture content. The Workbench may
validate and explicitly publish that request to the local emulator; neither
discovery nor template retrieval publishes a message. Broker acceptance
does not prove that the retrieval service processed it.

The service owns its retrieval-request topic, push subscription, retrieved
event topic, dead-letter topic, and dead-letter pull subscription. Its
`compose.yaml` starts the HTTP service and an idempotent resource provisioner.
The provisioner verifies that pre-existing subscriptions have the expected
topic and push endpoint rather than silently accepting incompatible resources.
It configures a 30-second push acknowledgment deadline, bounded retries, and a
dead-letter policy with a five-attempt limit. When a request subscription
already exists, the provisioner also verifies its acknowledgment deadline,
minimum and maximum retry backoff, dead-letter topic, and attempt limit.
These are configured policies, not verified runtime guarantees. The local
synthetic round trip manually republishes a request; it does not verify broker
redelivery timing, retry backoff, delivery-attempt counts, or dead-letter
forwarding. The emulator's support for delivery-attempt forwarding must not
be treated as proof of production IAM or dead-letter behavior.

Optional OpenTelemetry tracing is disabled unless
`OTEL_EXPORTER_OTLP_ENDPOINT` is configured. The service extracts W3C trace
context from Pub/Sub message attributes and propagates it to its output event.
Its spans cover synthetic fixture retrieval, normalization, and output
publication. Trace export is asynchronous and is not required for application
processing or Pub/Sub acknowledgment.

## Service contracts

The service owns both JSON contracts in [`contracts/`](contracts/):

- `email-retrieval-requested.v1.schema.json` is the input envelope, with
  `communication.email.retrieval.requested` and a provider-neutral
  `email_identity` containing provider, opaque source-account ID, source
  message ID, and optional source thread ID.
- `email-retrieved.v1.schema.json` is the output envelope,
  `communication.email.retrieved`. Its payload retains that same
  provider-neutral identity alongside normalized sender, subject, receive
  time, body text, and normalization-warning fields.

Both envelopes follow the logical fields in the Platform's accepted
[messaging and reliability ADR](https://github.com/robe-land/robe-platform-event/blob/develop/docs/decisions/0002-messaging-and-reliability.md).
The email business identity is the combination of provider, source-account
ID, and source-message ID; the optional source-thread ID supports conversation
correlation. These fields are distinct from the retrieved event's `event_id`
and from workflow `correlation_id`/`causation_id`. A deterministic event ID is
derived from the request event ID and the email business identity. Redelivery
of the same request therefore republishes byte-identical content with the same
event ID, while separate requests for the same email retain the same business
identity and represent distinct retrieval events. This contract supports
future persistence keyed by email business identity without adding persistence
to this increment.

The synthetic slice copies the request's `occurred_at` into the retrieved
event. It is not a measured Gmail retrieval time; copying it keeps occurrence
time stable across redelivery. Durable occurrence-time semantics are deferred
to live retrieval design, and no persistence is introduced for this
limitation.

The Gmail-specific fixture lookup and normalizer are private service
implementation details. They prefer plain text in multipart alternatives,
exclude attached parts, avoid logging message payloads, and report stable
warning codes for unavailable or malformed content. The body remains
untrusted text and must be escaped by downstream display contexts. No live
Gmail access, OAuth, scheduling, persistence, or tagging is included.

## Local synthetic round trip

Prerequisites: Docker Compose, Python 3.12+, the Platform checkout, and its
`robe-event-platform-dev` network. From the Platform repository, start only
the emulator (this does not require the Platform `.env` or start demos):

```sh
docker compose up -d pubsub
```

From this repository, build and start the service; the provisioner runs after
the HTTP health check:

```sh
docker compose up --build -d
```

The service is available at `http://127.0.0.1:18080`. Run the separately
scoped end-to-end test from this repository's virtual environment:

```sh
.venv/bin/python -m pytest tests/integration -q
```

It publishes a synthetic retrieval request, receives the normalized event
through a temporary pull subscription, republishes the same request to model
at-least-once redelivery, verifies stable event identity and content, then
deletes only its temporary subscription. It does not publish to the
demonstration topic or access the database. Leave the local emulator and
service running for interactive review; stop them with their own Compose
projects only when the environment is no longer needed.

For an optional local Collector and Jaeger workflow that correlates Workbench
message observation with service spans, follow the
[Platform tracing guide](https://github.com/robe-land/robe-platform-event/blob/develop/docs/development/first-vertical-slice.md#optional-local-distributed-tracing).

## Manual personal Gmail retrieval

Live retrieval is an explicit host-side CLI operation, separate from the
synthetic Workbench workflow. It lists at most 25 messages from the Gmail
`INBOX` label (default 5), reads only the first list page, and gets each
selected message in Gmail `full` format. Retrieval is sequential. It never
sends, modifies, labels, archives, or deletes mail; it does not fetch external
attachment bodies, paginate, schedule work, or persist email in an application
database.

The CLI stores its OAuth credentials and opaque local account identifier in
the host operating-system keyring. It fails closed if a usable keyring backend
is unavailable; it does not fall back to a plaintext token file. OAuth uses a
desktop client, a loopback callback, PKCE, and only the
`https://www.googleapis.com/auth/gmail.readonly` scope. OAuth client JSON and
tokens must remain outside the repository. The live path runs on the host so
no Gmail credentials need to be mounted into Docker.

### Google Cloud OAuth configuration

1. Create or select a Google Cloud project for this local OAuth client. In
   **APIs & Services > Library**, enable **Gmail API**. This does not deploy
   cloud infrastructure; `robe-gmail-private` below is only a local emulator
   project ID.
2. Configure **Google Auth Platform** with an accurate app name and support
   email ([OAuth consent setup](https://developers.google.com/workspace/guides/configure-oauth-consent)).
   For a personal Gmail account, select **External**, keep the app in
   **Testing**, and add the intended account as a test user. **Internal** is
   only for accounts in a managed Google Workspace organization.
3. Add only
   `https://www.googleapis.com/auth/gmail.readonly` under **Data Access**.
   Google classifies this as a restricted scope because it allows reading
   message contents ([scope reference](https://developers.google.com/identity/protocols/oauth2/scopes)).
   `gmail.metadata` is insufficient for message bodies.
4. Create an OAuth client with application type **Desktop app** and download
   its JSON configuration to a user-owned location outside this checkout,
   for example
   `~/.config/robe/email-gmail/desktop-client.json`. Do not commit or paste
   this file, tokens, authorization codes, or live message data.
5. In External/Testing mode, Google documents that refresh-token lifetime is
   limited to seven days when requesting scopes beyond basic profile scopes.
   Reauthorization may therefore be needed. Public or distributed use needs
   a separate review of Google restricted-scope verification and any
   applicable [security-assessment requirements](https://developers.google.com/identity/protocols/oauth2/production-readiness/restricted-scope-verification).

### Authorize and retrieve

Install the service and test dependencies in the host virtual environment:

```sh
pip install -e '.[test]'
```

Authorize interactively. The command opens Google consent in the browser,
binds a loopback callback, and saves the credential only in the OS keyring:

```sh
.venv/bin/robe-email-gmail authorize \
  --client-secrets "$HOME/.config/robe/email-gmail/desktop-client.json"
```

Start only the local Platform Pub/Sub emulator, from the Platform checkout:

```sh
docker compose up -d pubsub
```

Then run a manual bounded retrieval from this repository. Fish users can set
the emulator endpoint for the command session as shown:

```fish
set -lx PUBSUB_EMULATOR_HOST 127.0.0.1:8085
.venv/bin/robe-email-gmail retrieve-inbox --limit 5
```

The `--limit` range is 1–25; the default is 5. The command reports only
counts, a run identifier, the local project/topic, and sanitized failure
codes. It does not print message IDs, headers, subjects, addresses, bodies,
or raw Google API errors. A successful publish means the emulator accepted
the event, not that a downstream consumer processed it.

Live events are published under `projects/robe-gmail-private`, separate from
the synthetic `projects/robe-local` project. This is logical isolation in
the local emulator, **not an authenticated security boundary**; other local
clients may access either project. The Workbench queries only its configured
`robe-local` project, so its resource discovery omits the live project and
its supported observation and synthetic-publication interfaces reject live
project topics. This behavior is covered by Platform unit tests. Do not
reconfigure the Workbench to use the live project or treat the project ID as
access control.

Live retrieval, normalization, and publication spans contain only
operational attributes; do not enable automatic HTTP body/header capture.
The normalized email event itself contains sensitive content and is never
sent to the synthetic Workbench topic. The body remains untrusted text and
must be escaped by downstream display contexts.

To revoke access and remove the local keyring entry:

```sh
.venv/bin/robe-email-gmail revoke
```

If local keyring cleanup fails, the command reports that Google revocation
succeeded but local cleanup did not; remove the remaining entry through the
OS keyring manager. Google account access can also be reviewed at
[Google Account connections](https://myaccount.google.com/permissions).
