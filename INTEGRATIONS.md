# Integrations — diddi-pay-backend

> Outside view: how this module talks to the other DiddiFree modules.
> Everything in "Exposes" is a **contract**. Changing it follows the contract-change rule in `coord/PROTOCOL.md`.
> Last checked against code: 2026-11-24 (commit 8156e1b). Mark anything unsure as "not verified".

Consumers were checked by reading sibling folders under `D:\DIDDI-DEV` (read-only). Repos that are not cloned there (DiddiRadar/Pilotage) are "not verified". All paths below are under the prefix `/payfund/v1` unless a full path is written.

## 1. Exposes (others depend on this)

### HTTP / WebSocket APIs
| Endpoint or group | Auth (user JWT / S2S / none) | Known consumers | Defined in (file) |
|---|---|---|---|
| `GET /health`, `GET /ready` | none | `docker-compose.yml` healthcheck (`/ready`); `diddi-admin` and `diddi-observe` probes — exact path they call not verified | `payfund_app/main.py`, `payfund_app/core/observability/health.py` |
| `GET /internal/metrics` (root path, no prefix) | static bearer (`METRICS_BEARER_TOKEN` / `METRICS_TOKEN`), optional CIDR list, off unless `METRICS_ENABLED=true` | `diddi-observe` (`registry/services.json` lists `diddipay` with `known_path: /internal/metrics`, state `inventoried`, metrics not enabled) | `payfund_app/core/observability/metrics.py` |
| `POST /payment-intents`, `GET /payment-intents/{id}`, `GET /payment-intents`, `POST /payment-intents/{id}/cancel`, `GET /payment-intents/{id}/financial-summary` | S2S service token, scope `diddipay:payment-intents:write` or `:read`; legacy `X-Client-ID` + `X-Service-Key` | `diddi-go-backend` (`app_base/modules/payment/infra/diddipay_client.py`); `diddi-send` (`app/modules/delivery/infra/diddipay_client.py`); `diddifood-backend` (`app/modules/payments/infra/diddipay_adapter.py`); `diddifree-frontend` (`packages/diddipay/lib/src/data/datasources/payment_intent_remote_datasource.dart` — see Open questions) | `payfund_app/modules/payments/presentation/routers.py` |
| `POST /payment-intents/{id}/refunds` | S2S, scope `diddipay:payment-intents:refund` | `diddifood-backend` (same adapter) | same file |
| `POST /payouts`, `GET /payouts/fee-quote` (ticket 419), `GET /payouts/{id}`, `GET /payouts?business_reference=`, `GET /payouts/{id}/financial-summary` | S2S, scope `diddipay:payouts:write` or `:read`; same legacy fallback | `diddi-go-backend` (driver withdrawals); `diddi-send` (`app/modules/wallet/payout_client.py`); `diddifood-backend` (`app/modules/payouts/infra/diddipay_adapter.py`); `diddifree-frontend` (`payout_remote_datasource.dart` — see Open questions); `diddi-shop` planned (seller withdrawals, ticket 323) | `payfund_app/modules/payments/presentation/payout_router.py` |
| `/wallet/*` user routes (balance, recipient lookup, pin, deposit, withdraw, transfer, pay/merchant, qr, transactions) — tagged `wallet-legacy`, deprecated | user JWT (DiddiFreeID); money routes need `Idempotency-Key`; some need a step-up proof | `diddifree-frontend` (`packages/diddipay/lib/src/data/datasources/wallet_remote_datasource.dart`) | `payfund_app/modules/wallet/presentation/routers.py` |
| `/wallet/ops/*` (backfill, provisioning, kyc, outbox, pin reset, reconcile, paystack pending/summary/inspection) | user JWT with `role = admin` | `diddi-admin` (`backend/app/modules/integrations/adapters.py`: `ops/paystack/pending`, `/summary`, `/{id}`, `/{id}/reconciliations`) | same file |
| `/fund/*` (campaigns, invest, invest/payment, payment-orders, loans, simulate, schedule, repay) | user JWT | `diddifree-frontend` (`packages/diddifund/lib/src/data/datasources/fund_remote_datasource.dart`) | `payfund_app/modules/fund/presentation/routers.py` |
| `POST /fund/payments/webhooks/diddipay` | HMAC-SHA256 in `X-DiddiPay-Signature` + `X-DiddiPay-Event-ID` | DiddiPay itself (the payment worker, target `diddifund`) | same file, `fund/infra/callback_security.py` |
| `/internal/backoffice/*` (capabilities, payments list/detail, `payments/{id}/callbacks/{event_id}/retry`, `payments/{id}/settlements`, `commands/{id}`) | S2S, scopes `diddipay:operations:read` / `:write`, client id in `BACKOFFICE_CLIENT_IDS`; commands need `X-Backoffice-Actor`, `X-Backoffice-Command-Id`, `Idempotency-Key` | `diddi-admin` (reads in `backend/app/modules/integrations/adapters.py`, `diddipay_modern.py`; commands `retry_payment_callback`, `record_payment_settlement` in `backend/app/modules/commands/worker.py` — exact call path not verified) | `payfund_app/modules/payments/presentation/backoffice_router.py` |
| `/internal/support/payment/{id}/context`, `/internal/support/refund-requests` (POST, GET by id) | S2S, scopes `diddipay:support-context:read` / `diddipay:support-actions:refund-request`, client id in `SUPPORT_CLIENT_IDS`; refund needs `X-Support-Operator-ID`, `X-Support-Delegation-ID`, `X-Support-Command-ID`, `Idempotency-Key` | DiddiSupport — not verified (no HTTP call to these paths found in `diddi-support/src`). `diddi-comms` lists it as `proposed` only (`manifests/diddicomms.v1.json`) | `payfund_app/modules/payments/presentation/support_router.py` |
| `/internal/pilotage/{capabilities,daily-summary,accounting-summary,health-summary}`, `/internal/v1/payment-summary` (contract `pilotage.v1`) | S2S, subject `service:pilotage`, scope `diddipay:payment-summary:read` (legacy `payment-summary:read` accepted), client id = `PAYMENT_SUMMARY_CLIENT_ID` | DiddiRadar — not verified (repo not cloned) | `payfund_app/modules/payments/presentation/summary_router.py` |
| `POST /payments/webhooks/paystack`, `POST /wallet/webhooks/paystack` | provider signature (`X-Paystack-Signature`, HMAC SHA-512 of raw body; the legacy wallet route's check was not read in detail) | Paystack (external) | `payments/presentation/webhook_router.py`, `wallet/presentation/routers.py` |
| `POST /webhooks/{processor}/{payments\|deposits\|refunds\|payouts}` (generic, ticket 110; 404 if the processor does not declare that callback kind). PawaPay is also mounted at the root without `/payfund/v1`; `/payments/webhooks/{paystack,cinetpay}` stay as aliases | PawaPay signature when `PAWAPAY_CALLBACK_SIGNATURE_REQUIRED=true` | PawaPay (external) | `payments/presentation/webhook_router.py`, mounts in `payfund_app/main.py` |

> `CreatePaymentIntentRequest.network` accepts `orange`, `wave`, `mtn`, `moov` (moov added 2026-11-28, ticket 051, non-breaking; contract-change tickets 111-115 sent to diddi-go-backend, diddi-send, diddifood-backend, diddifree-frontend, tests). Availability per processor is decided by its capabilities (422 `PAYMENT_METHOD_UNAVAILABLE`).

> **Payouts: read `docs/diddipay-payouts-contract-v1.md` first.** Same contract for every module: destination, callbacks (same target as payments), phone format, DiddiPay's payout fee (ticket 419: `PAYMENT_PAYOUT_FEES`, taken from `amount`, quote with `GET /payouts/fee-quote`, default none), and the checklist to plug a new module in (ticket 323).

> Payer fields (ticket 227, behind `PAYMENT_STRICT_PAYER_FIELDS`, default `false`): `network` required when `channel=mobile_money` (422 `NETWORK_REQUIRED`); `customer_phone` and payout `beneficiary_destination.phone`, when sent, must be E.164 `^\+[1-9]\d{7,14}$` (422 `PHONE_INVALID_FORMAT`, `details.field` names the field). Flag off: accepted and logged as `payment.payer_fields_missing` (client_id, fields; no phone value). Contract-change tickets 229 (diddi-go-backend, ready) and 230 (diddi-send, not ready: its app sends no network yet). DiddiFood sends no `network` and the phone as typed: not ticketed yet. Turn the flag on only when that log is quiet.

Contract source of truth: `docs/api/openapi.json`, generated from code by `scripts/generate_openapi.py` and guarded by `tests/test_openapi_snapshot.py`. Runtime copy: `/payfund/v1/openapi.json`. Human-readable: `docs/api/API_CONTRACT.md`, `docs/api/error-catalog.md`, `docs/diddipay-payouts-contract-v1.md`, `docs/diddipay-backoffice-contract-v1.md`, `docs/diddipay-support-contract-v1.md`, `docs/diddipay-pilotage-contract-v1.md`. Error body: `{"error": {"code", "message", "details", "request_id"}}` (`payfund_app/core/errors.py`).

### Events published
Payment events leave through the SQL outbox `payments.outbox_events` and the `payment-worker`. The transport is one of two, chosen by `PAYMENT_EVENT_TRANSPORT` (default `http_callback`).

| Stream / topic | Event name | Payload defined in | Known consumers |
|---|---|---|---|
| Signed HTTP POST to the URL in `PAYMENT_CALLBACK_TARGETS[<client_id>]` | `payment.succeeded` | `payfund_app/modules/payments/application/success.py` | `diddi-go-backend` (`POST /internal/webhooks/diddipay`); `diddi-send` (`POST /internal/webhooks/diddipay`, `app/modules/wallet/webhook_router.py`); `diddifood-backend` (`/payments/webhooks/diddipay`, `app/modules/payments/presentation/router.py`, mount prefix not verified); DiddiFund in this repo |
| `payment.failed`, `payment.cancelled` (ticket 116; only async outcomes: provider callback or re-check; same envelope, `data` adds `failure_code`, `failure_message`) | `payfund_app/modules/payments/application/success.py` | `diddi-go-backend` (`POST /internal/webhooks/diddipay`); `diddi-send` (`POST /internal/webhooks/diddipay`, `app/modules/wallet/webhook_router.py`); `diddifood-backend` (`/payments/webhooks/diddipay`, `app/modules/payments/presentation/router.py`, mount prefix not verified); DiddiFund in this repo |
| same | `payout.<status>` (`pending`, `processing`, `succeeded`, `failed`, `disputed`) | `_enqueue_status` in `payfund_app/modules/payments/application/payouts.py` | `diddi-go-backend` (matches by `payout_id` / `business_reference`); `diddifood-backend` (handles types starting with `payout.`); `diddi-send` — not verified |
| same, to the client that **owns the intent** (`intent.client_id`) | `diddipay.refund.<succeeded|failed|unknown>.v1` (`unknown` = provider answer uncertain, a final `succeeded`/`failed` follows) | `_enqueue_refund_event` in `payfund_app/modules/payments/application/refunds.py` (refund create, refund webhook `refund_webhooks.py`, refund re-check `refund_reconciliation.py`); support refunds also through `_enqueue_refund_result` in `presentation/support_router.py` | `diddi-go-backend` (`modules/payment/application/services.py`); `diddi-send` (`modules/wallet/webhook_router.py`); `diddi-shop` not yet (ticket 278); `diddifood-backend` not found |
| Redis Stream `diddipay.payment.events.v1` (`PAYMENT_REDIS_STREAM`), only when `PAYMENT_EVENT_TRANSPORT=redis_stream` | same three events, one field `event` holding the JSON envelope | `RedisStreamEventSender` in `payfund_app/modules/payments/infra/callback_delivery.py` | none found in sibling repos |
| Redis Pub/Sub channel `diddifree.events` (`EVENT_BUS_CHANNEL`) | `payment.completed` (legacy wallet transaction completed) | `_publish_completed` in `payfund_app/modules/wallet/application/use_cases.py`, format in `shared_kernel/events/types.py` | none found in sibling repos |

- HTTP envelope (the signed body): `{"id", "type", "occurred_at", "data"}`, compact JSON with sorted keys. Headers: `X-DiddiPay-Event-ID`, `X-DiddiPay-Signature` (hex HMAC-SHA256 of the raw body with the target's secret), plus `traceparent` / `X-Request-ID` when present. Code: `HttpSignedCallbackSender` in `payments/infra/callback_delivery.py`.
- `payment.succeeded` data keys: `event_id`, `payment_intent_id`, `business_reference`, `amount`, `currency`, `status`.
- `diddipay.refund.*.v1` data keys: `event_version`, `refund_id`, `payment_intent_id`, `owner_client_id`, `business_reference`, `amount` (this refund), `currency`, `status`, `provider_status`, `provider_reference`, `processor`, `reason`, `recover_from_payee`, `occurred_at`.
- `payout.*` data keys: `payout_id`, `business_reference`, `beneficiary_reference`, `amount` (gross), `fee`, `net_amount` (ticket 419), `currency`, `status`, `failure_reason`, `metadata`.
- Delivery is at-least-once. Any non-2xx answer is a failure. Retries use exponential backoff; after 10 failures the row becomes `dead_letter`. A missing target for a `client_id` also counts as a failure.
- `payment.failed` / `payment.cancelled` data add `failure_code`, `failure_message` and `failure_reason` (ticket 228: stable values `insufficient_funds`, `cancelled_by_user`, `operator_refused`, `expired`, `invalid_phone`, `network_unavailable`, `processor_error`, `unknown`; treat any other value as `unknown`). The same `failure_reason` field is on `PaymentIntentResponse`, `PaymentAttemptResponse`, `PayoutResponse` and `payout.*` data.
- `POST /payment-intents/{id}/cancel` (ticket 226) is allowed while the intent is `requires_action` or `processing` and the attempt is `pending` or `requires_action`; it sends `payment.cancelled`.
- **A module can receive `payment.succeeded` after `payment.failed` or `payment.cancelled`** (tickets 226, 022): when the provider confirms a late payment (webhook, or re-check up to 2 hours after creation), the intent reopens as `succeeded`. Consumers must accept this transition. An unpaid Paystack page stays `requires_action` up to 60 minutes, then fails with `failure_code` `PAYMENT_PAGE_EXPIRED` (`failure_reason` `expired`). Same for an unpaid PawaPay page, which stays `processing` up to 60 minutes (ticket 606). A payment with no final provider answer 2 hours after creation fails with `failure_code` `PAYMENT_VERIFICATION_TIMEOUT` (`failure_reason` `expired`, ticket 656); a later provider confirmation can still turn it `succeeded`. Contract notes sent: tickets 229 (DiddiGo), 230 (DiddiSend).
- The `client_id` in `PAYMENT_SERVICE_CLIENT_IDS`, `PAYMENT_CALLBACK_TARGETS` and `PAYMENT_CHECKOUT_RETURN_TARGETS` must be the exact client id inside the caller's DiddiFreeID token (staging example: DiddiFood is `diddifood-staging-diddipay`). A different name gives `403 SERVICE_CLIENT_FORBIDDEN` or events that are never delivered.

### Other (tokens, JWKS, shared files, packages)
| What | Known consumers | Defined in |
|---|---|---|
| Audience `diddipay` and scope names (`diddipay:payment-intents:read|write|refund`, `diddipay:payouts:read|write`, `diddipay:operations:read|write`, `diddipay:support-context:read`, `diddipay:support-actions:refund-request`, `diddipay:payment-summary:read`) | `diddi-go-backend`, `diddi-send`, `diddifood-backend`, `diddi-admin`; DiddiFreeID must register them (not verified) | defaults in `payfund_app/core/config.py` (each one can be overridden by env) |
| Backoffice manifest (resources, command paths, scopes) | `diddi-admin` (sync method not verified) | `docs/manifests/diddipay-backoffice-v1.json` |
| Observability manifest and onboarding templates | `diddi-observe` (not verified) | `deploy/diddiobserve/manifest.v1.json`, `deploy/diddiobserve/*.template` |
| Return-target keys `<client_id>:<return_target>` for the browser redirect after checkout | modules that send `return_target` on `POST /payment-intents` | `PAYMENT_CHECKOUT_RETURN_TARGETS`, `payments/presentation/checkout_return.py` |
| Merchant QR token format (HMAC signed) | `diddifree-frontend` (treats it as opaque — not verified) | `payfund_app/modules/wallet/domain/qr.py` |
| Docs portal (mkdocs) | humans | `mkdocs.yml`, `Dockerfile.docs`, `docker-compose.docs.yml` |

DiddiPay publishes no JWKS and no shared package.

## 2. Consumes (this module depends on others)

### Calls to other modules
| Module (repo) | What is called | Why | Client code (file) | Config / env var | If it is down |
|---|---|---|---|---|---|
| DiddiFreeID (`diddifree-auth`) | JWKS `GET .../identity/v1/.well-known/jwks.json` | Verify user, service and step-up JWTs locally (RS256). No other call to DiddiFreeID exists. | `payfund_app/core/security.py` (`PyJWKClient`, keys cached) | `DIDDIFREEID_JWKS_URL`, `DIDDIFREEID_ISSUER`, `DIDDIFREEID_STEP_UP_MAX_TTL_SECONDS` | Tokens whose key is not cached are refused with 401 (`UNAUTHENTICATED`). |
| DiddiGo, DiddiSend, DiddiFood (their webhook endpoints) | `POST` to the URL configured per `client_id` | Tell the owning module that a payment or payout changed | `payments/infra/callback_delivery.py`, `payments/application/deliveries.py`, loop in `payfund_app/ops/__main__.py` | `PAYMENT_CALLBACK_TARGETS` (JSON map `client_id → {url, secret}`), `PAYMENT_EVENT_TRANSPORT` | Event stays in `payments.outbox_events`, retried, then `dead_letter`. Visible in `/internal/pilotage/health-summary` and `python -m payfund_app.ops payment-events-status`. Backoffice can retry. |

DiddiPay does not request service tokens: it never calls another DiddiFree module with S2S auth. It calls no DiddiMap, DiddiFiles, DiddiRewards, DiddiComms or DiddiSupport API.

### Events consumed
| Stream / topic | Event | From (repo) | Handler (file) |
|---|---|---|---|
| Redis Pub/Sub channel `diddifree.events` (`EVENT_BUS_CHANNEL`, on `REDIS_URL`) | `user.registered` → create wallet account + index phone | DiddiFreeID — **mismatch, see Open questions** | `on_user_registered` in `payfund_app/modules/wallet/infra/subscribers.py` |
| same | `user.updated` → re-index phone | same | `on_user_updated`, same file |
| same | `user.suspended` → freeze wallet account | same | `on_user_suspended`, same file |
| DiddiPay's own signed callback | `payment.succeeded` for `client_id = diddifund` | this repo | `diddipay_event` in `payfund_app/modules/fund/presentation/routers.py` → `FundPaymentUseCases.apply_event` |

Listener: `RedisEventBus` in `payfund_app/shared_kernel/events/bus.py`, started in the app lifespan (`payfund_app/main.py`). Pub/Sub has no replay: a message sent while the app is down is lost.

### External services (not DiddiFree)
| Service | Used for | Config / env var |
|---|---|---|
| Paystack | PaymentIntent collection, refunds, legacy wallet deposits; signed webhooks | `PAYSTACK_SECRET_KEY`, `PAYSTACK_WEBHOOK_SECRET`, `PAYSTACK_BASE_URL`, `PAYSTACK_ENVIRONMENT` |
| PawaPay | Mobile money deposits, refunds, payouts (PaymentIntent and legacy wallet); callbacks | `PAWAPAY_API_TOKEN`, `PAWAPAY_BASE_URL`, `PAWAPAY_CALLBACK_URL`, `PAWAPAY_PAYOUT_CALLBACK_URL`, `PAWAPAY_DEPOSIT_CALLBACK_URL`, `PAWAPAY_REFUND_CALLBACK_URL`, `PAWAPAY_CALLBACK_SIGNATURE_REQUIRED`, `PAWAPAY_PUBLIC_KEYS_URL` |
| CinetPay | Hosted payment page and mobile-money payouts (`payments/infra/cinetpay_processor.py`) | `CINETPAY_API_KEY`, `CINETPAY_API_PASSWORD`, `CINETPAY_BASE_URL`, `CINETPAY_COUNTRY` |
| Jèko | Hosted payment page and payouts, no sandbox (`payments/infra/jeko_processor.py`) | `JEKO_API_KEY`, `JEKO_API_KEY_ID`, `JEKO_STORE_ID`, `JEKO_BASE_URL`, `JEKO_WEBHOOK_SECRET` |
| Sandbox / stub gateways (in-process, no network) | Local and test | `PAYMENT_PROCESSOR_MODE`, `PAYMENT_GATEWAY_MODE`, `PAYMENT_GATEWAY_AUTOCONFIRM` |
| OTLP collector (DiddiObserve) | Logs and traces export | `OTEL_EXPORTER_OTLP_ENDPOINT`, `OTEL_EXPORTER_OTLP_LOGS_ENDPOINT`, `OTEL_EXPORTER_OTLP_TRACES_ENDPOINT`, `OTEL_EXPORTER_OTLP_HEADERS`, `OTEL_LOGS_ENABLED`, `TRACING_ENABLED`, `TRACING_SAMPLE_RATE` (overlay `docker-compose.diddiobserve.yml`) |
| Own Redis (`redis` service in `docker-compose.yml`) | Pub/Sub bus and optional payment stream | `REDIS_URL` |

A processor is registered only when its credentials are set (`get_processor_registry` in `payments/presentation/deps.py`). `PAYMENT_PROCESSOR_MODE` picks the default for new operations; a request may send `processor` to override it.

## 3. Auth between modules
**How DiddiPay proves who it is.** Only on outgoing callbacks: the raw JSON body is signed with HMAC-SHA256 using the secret of the target (`PAYMENT_CALLBACK_TARGETS[<client_id>].secret`) and sent in `X-DiddiPay-Signature`, with the event id in `X-DiddiPay-Event-ID`. The receiver must hold the same secret (in DiddiGo, DiddiSend and DiddiFood the variable is named `DIDDIPAY_CALLBACK_SECRET`; for DiddiFund it is `DIDDIFUND_DIDDIPAY_CALLBACK_SECRET`). Callback URLs must be HTTPS unless the host is `localhost`, `127.0.0.1`, `app` or `payfund-app` (`PaymentCallbackSettings` in `core/config.py`).

**How DiddiPay checks callers** (`payfund_app/core/security.py`).
- Users: `Authorization: Bearer`. RS256 signature through JWKS, `sub` and `exp` required, claim `status` must be `active`. Issuer and audience are not checked for user tokens. Admin routes need claim `role = admin`.
- Step-up proof (sensitive wallet actions): RS256, issuer `DIDDIFREEID_ISSUER`, claims `purpose`, `jti`, same `sub` as the user, short lifetime. Used once (`wallet.consumed_step_up_proofs`).
- Services: Bearer service token + header `X-Client-ID`. Checked: RS256 signature, issuer, audience `diddipay`, `token_type` and `role` = `service`, `status` = `active`, `sub` starts with `service:`, `client_id` claim equals `X-Client-ID`, client id in the allowlist for that route group, at least one required scope (`decode_service_token`).
- Client allowlists: `PAYMENT_SERVICE_CLIENT_IDS` (falls back to the ids in `PAYMENT_SERVICE_KEYS`), `BACKOFFICE_CLIENT_IDS`, `SUPPORT_CLIENT_IDS`, `PAYMENT_SUMMARY_CLIENT_ID`. Pilotage also requires subject `service:pilotage`.
- Legacy fallback for PaymentIntent and Payout routes: `X-Client-ID` + `X-Service-Key` compared with `PAYMENT_SERVICE_KEYS` (`client:key,client:key`), while `PAYMENT_SERVICE_KEY_FALLBACK_ENABLED=true`. No scope is enforced on this path.
- A caller only sees its own data: intents and payouts are filtered by `client_id`.
- Provider webhooks: provider signatures (Paystack HMAC SHA-512; PawaPay signature with public keys when enabled).
- Metrics: bearer equal to `METRICS_BEARER_TOKEN` (alias `METRICS_TOKEN`), optional `METRICS_ALLOWED_CIDRS`.

## 4. If you change X, tell Y
| If you change... | These repos must know | How they are affected |
|---|---|---|
| `/payment-intents*` paths, request or response fields, `next_action` shape, `Idempotency-Key` rule | `diddi-go-backend`, `diddi-send`, `diddifood-backend`, `diddifree-frontend`, `tests` | Payments cannot be created or read. |
| `/payouts*` paths or fields | `diddi-go-backend`, `diddi-send`, `diddifood-backend`, `diddifree-frontend` | Driver, courier and restaurant withdrawals. |
| `PaymentIntentStatus`, `PayoutStatus`, `RefundStatus` values (`payments/domain/entities.py`) | same four repos, `diddi-admin` | Status strings travel in API bodies and callbacks. |
| Callback envelope, header names, signature method, event names or `data` keys | `diddi-go-backend`, `diddi-send`, `diddifood-backend` (and DiddiFund here) | Callbacks rejected or ignored; payments stay pending on their side until they poll. |
| `PAYMENT_CALLBACK_TARGETS` entries or secrets | the module of that `client_id` and whoever runs the Portainer stacks (human) | Signature mismatch → dead letters. |
| Scope names, audience `diddipay`, client-id allowlists | `diddifree-auth` (client registration) and every S2S caller | Callers get 401/403. |
| Turning off `PAYMENT_SERVICE_KEY_FALLBACK_ENABLED` or `PAYMENT_CALLBACK_URL_FALLBACK_ENABLED` | `diddi-go-backend`, `diddi-send`, `diddifood-backend` | Callers still on `X-Service-Key` or raw `callback_url` are refused. |
| `PAYMENT_CHECKOUT_RETURN_TARGETS` keys | modules sending `return_target` | `422 PAYMENT_RETURN_TARGET_FORBIDDEN`. |
| `return_context` (ticket 404, additive) | modules sending `return_target` that need a per-payment value on return (DiddiGo) | Added to the configured URL as `?return_context=<value>`; `[A-Za-z0-9._-]{1,128}`, else 422 validation; without `return_target`: `422 PAYMENT_RETURN_CONTEXT_WITHOUT_TARGET`. Contract-change tickets to diddi-go-backend, diddi-send, diddifood-backend, diddi-shop. |
| `/wallet/*`, `/fund/*` user routes, step-up or PIN behaviour | `diddifree-frontend` | Wallet and DiddiFund screens. |
| `/wallet/ops/*`, `/internal/backoffice/*`, `docs/manifests/diddipay-backoffice-v1.json` | `diddi-admin` | Backoffice screens and commands fail. |
| `/internal/support/*` | `diddi-support` (and `diddi-comms`, which hosts it) | Support payment context and refunds. |
| `/internal/pilotage/*`, `/internal/v1/payment-summary` | DiddiRadar (not cloned — tell the PM) | KPI and accounting collection. |
| Error body shape or error codes | all HTTP consumers (which codes each one reads is not verified) | Error handling keyed on `code`. |
| `/health`, `/ready`, `/internal/metrics`, log or trace fields | `diddi-observe`, `diddi-admin`, `tests` | Probes, scraping, dashboards. |
| Event bus channel or message format (`diddifree.events`) | `diddifree-auth` | Wallet provisioning and freeze on suspension. |
| `docker-compose.yml` env var names | whoever runs the Portainer stack (human) | Variables silently ignored at deploy. |

## 5. Open questions
- **Answer to DiddiGo's open question.** DiddiPay learns each module's webhook URL only from its own env var `PAYMENT_CALLBACK_TARGETS` (JSON, keyed by `client_id`). The `callback_url` sent on `POST /payment-intents` is the browser return URL, never the webhook URL.
- **DiddiFreeID events probably never arrive.** DiddiPay listens on Redis **Pub/Sub** channel `diddifree.events` on its own Redis. `diddifree-auth` publishes with `XADD` to the Redis **Stream** `identity.events` (`identity_app/shared_kernel/events/bus.py`). Different mechanism, different name. So `user.registered` / `user.updated` / `user.suspended` handlers look dead across services: wallets are created lazily on first balance read, but **a suspended user's wallet is not frozen by event**, and `wallet.user_phones` is not fed. Staging behaviour not verified.
- **DiddiFood calls a route that does not exist.** `diddifood-backend/app/modules/payments/infra/diddipay_adapter.py` posts to `/refunds` (no intent id) for one refund path. DiddiPay only has `POST /payment-intents/{id}/refunds`.
- **Frontend calls S2S-only routes.** `diddifree-frontend/packages/diddipay` posts to `/payment-intents` and `/payouts` through the user API client. Those routes accept only a service token or a service key; no such header was found in the frontend. Whether these calls work, or go through another backend, is not verified.
- **Only `payment.succeeded` is pushed.** DiddiGo, DiddiSend and DiddiFood must poll to learn about failures. Whether each one does is not verified here.
- **Redis Stream transport has no reader.** `PAYMENT_EVENT_TRANSPORT=redis_stream` writes to `diddipay.payment.events.v1` on DiddiPay's own Redis; no sibling repo reads it, and it is not wired to `diddi-general-redis`.
- **`payment.completed` on Pub/Sub has no reader** in sibling repos.
- **DiddiSupport consumer not verified.** `diddi-support` knows the action `diddipay.refund` but no HTTP client for `/internal/support/*` was found in `diddi-support/src`. See `docs/integrations/diddisupport.md` (not read in full).
- **Refund result events** are stored under the support caller's `client_id`; they are delivered only if `PAYMENT_CALLBACK_TARGETS` has an entry for that id. Not verified in any deployed config.
- **`PAYMENT_CALLBACK_ALLOWLIST`** is read by the code but not forwarded by `docker-compose.yml`.
- **DiddiAdmin token for `/wallet/ops/*`**: these routes need a user JWT with `role = admin`. Which token DiddiAdmin sends is not verified.
- **DiddiRadar** (pilotage consumer) and **diddi-review-worker** (`app/adapters/diddipay.py` is an empty placeholder) are not real verified consumers.
- Other sibling `INTEGRATIONS.md` files did not exist yet (only `diddi-go-backend`), so consumer claims come from grepping their code. `.env*` files and `DiddiPay_DiddiGo_Env_Routes_Matrix.md` were not read; env var names come from `payfund_app/core/config.py` and `docker-compose*.yml`.

## Correlation headers (ticket 176)
- **Accepted on every route:** `X-Request-ID` (`[A-Za-z0-9._-]{1,128}`, else replaced by a generated id), `X-Correlation-ID` only when `X-Request-ID` is absent, W3C `traceparent` / `tracestate`. Every response carries `X-Request-ID`.
- **Sent on every outgoing call:** `X-Request-ID`, tracing on or off. `traceparent` is added when tracing is on. Covered: PawaPay, CinetPay, Paystack, Jeko, the legacy wallet gateways, and the signed module callbacks (DiddiGo, DiddiSend, DiddiFood, DiddiShop, DiddiFund). Outside providers included, per decision D9. The internal-host allow-list goes in `core/observability/tracing.py` `_propagate_to`.
- **Async:** module callbacks and Redis stream events carry the request id and traceparent of the request that created the event, not the worker's. Worker runs log with their own `worker-<hex>` id.
