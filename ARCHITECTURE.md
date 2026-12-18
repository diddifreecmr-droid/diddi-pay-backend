# Architecture — diddi-pay-backend

> Inside view of this module. Read this before touching code.
> Last checked against code: 2026-11-24 (commit 8156e1b); processor ports section updated 2026-11-28 (ticket 110, branch refactor/110-processor-ports). Anything not checked is marked "not verified".

## 1. Purpose
DiddiPay + DiddiFund in one FastAPI process (`payfund_app`). DiddiPay collects and pays out money for the other modules through a provider-neutral `PaymentIntent` / `Payout` API, and hides the payment providers (Paystack, PawaPay, CinetPay, Jèko, sandbox). DiddiFund owns investment campaigns and loans. A legacy user wallet (double-entry ledger, PIN, QR, transfers) is still live during the migration.
It does NOT own identity (DiddiFreeID issues all tokens), the business facts of a ride / delivery / order (the calling module keeps them), or driver/courier wallets (DiddiGo and DiddiSend keep their own).

## 2. Stack
- Language: Python >= 3.11 (`pyproject.toml`, image `python:3.11-slim`).
- Framework: FastAPI + uvicorn, one process, modular monolith (`payfund_app/main.py`).
- Database: PostgreSQL 16, SQLAlchemy 2 **synchronous** + psycopg 3 (`payfund_app/core/database.py`; the reason is written there).
- Migrations: Alembic (`alembic/`), run at container start by `docker-entrypoint.sh`.
- Redis 7: Pub/Sub event bus for the legacy wallet; optional Redis Stream target for payment events.
- HTTP client: httpx (sync). JWT: PyJWT RS256 through JWKS. PIN hashing: argon2-cffi.
- Observability: prometheus-client, OpenTelemetry OTLP HTTP (`payfund_app/core/observability/`).
- Tooling: pip (`pip install -e ".[dev]"`), pytest. No lock file, no linter config, no CI workflow in the repo.
- Docs portal: mkdocs-material (`mkdocs.yml`, `Dockerfile.docs`).

## 3. Layout
| Path | What lives there |
|---|---|
| `payfund_app/main.py` | App creation, lifespan (production config guard, event bus start, outbox relay), CORS, all router mounts under `/payfund/v1`, `/health`, `/ready`. |
| `payfund_app/core/` | `config.py` (all settings), `database.py` (engine, session per request), `security.py` (JWT checks), `errors.py` (`AppError`, error body), `production_readiness.py`, `observability/`. |
| `payfund_app/modules/payments/` | DiddiPay core: PaymentIntent, attempts, refunds, payouts, provider webhooks, reconciliation, financial journal, outbox to modules, backoffice / support / pilotage internal routers. |
| `payfund_app/modules/payments/infra/*_processor.py` | One adapter per provider: `paystack`, `pawapay`, `cinetpay`, `jeko`, `sandbox`. |
| `payfund_app/modules/wallet/` | Legacy wallet: accounts, ledger, deposit/withdraw, transfer, merchant QR, PIN, step-up, ops routes, its own gateways (`infra/gateways.py`, `infra/pawapay_gateway.py`). |
| `payfund_app/modules/fund/` | DiddiFund: campaigns, investments, loans, repayment schedule, external-payment orders, receiver of DiddiPay events. |
| `payfund_app/shared_kernel/` | Ports between modules (`contracts/`), event bus (`events/bus.py`), event names (`events/types.py`), structured logging (`logging.py`). |
| `payfund_app/ops/` | CLI `python -m payfund_app.ops <command>` and the long-running `payment-worker` (`__main__.py`, `maintenance.py`, `worker_health.py`). |
| `alembic/versions/` | 27 migration files. |
| `tests/` | 61 in-process test files; need a Postgres test database. |
| `tests_live/` | Black-box suite against a deployed instance (`tests_live/README.md`). Not run by plain `pytest`. |
| `docs/` | Generated OpenAPI (`docs/api/openapi.json`), contracts (backoffice, support, payouts, pilotage), manifests, ADR, runbooks. |
| `deploy/`, `docker-compose*.yml`, `Dockerfile*`, `docker-entrypoint.sh` | Build, deployment, observability stack and DiddiObserve onboarding files. |
| `scripts/` | `generate_openapi.py`, `split_env.ps1`, observability validators. |
| Root `*.md` | Contracts and briefs (`DiddiPay_Contrat_API.md`, `S2S_Integration_Brief.md`, `DiddiPay_Migration_Runbook.md`, ...). Several are marked legacy in `README.md`. |

## 4. Layers and rules
Each module is a vertical slice: `presentation/` (routers, schemas, deps) → `application/` (use cases, ports) → `domain/` (entities, errors) ← `infra/` (SQLAlchemy models, repositories, provider adapters).
- `payments/application` depends on ports in `payments/application/ports.py`. Routers build use cases by hand with concrete repositories (no DI container).
- Processor adapters implement small role ports (`CollectionPort`, `RefundPort`, `PayoutPort`, `PaymentWebhookPort`, `RefundWebhookPort`, `PayoutWebhookPort`) and declare them in `ProcessorCapabilities` (`directions`, `webhooks`). Use cases check the flag first: `ProcessorRegistry.get_capable` / `get_receiver` / `require_webhook` (`processor_router.py`). A refund on a processor without REFUND is a 409 before any row is written (ticket 110). `tests/test_processor_capabilities.py` checks every declared role has a real method.
- Which processors exist is declared once in `payments/infra/processor_plugins.py` (`PLUGINS`: name, required settings, priority, builder, callback builder). `deps.get_processor_registry` and the webhook dependencies loop over it; `PAYMENT_PROCESSOR_MODE` naming an unconfigured processor fails with 503 `PROCESSOR_NOT_CONFIGURED` (also a `ValueError`). Adding a processor = adapter file + settings in `core/config.py` + one plugin entry. `core/production_readiness.py` is unchanged (production still requires `paystack`).
- Refund reconciliation (ticket 023): each worker cycle, `reconcile_pending_refunds` (`ops/maintenance.py` → `application/refund_reconciliation.py`) reads back refunds still `pending`/`processing` after 5 min from processors declaring `refund_verification` (Paystack: `GET /refund/{id}`), and applies a final answer through `RefundWebhookUseCases.process_event` (same inbox, amount check, accounting and `diddipay.refund.*.v1` event as a callback). PawaPay refunds still finish by callback.
- One HTTP request = one DB session = one transaction (`get_session` in `core/database.py`). Payment use cases also commit explicitly through `SqlAlchemyUnitOfWork` before any network call to a provider.
- `fund` must not import `payfund_app.modules.wallet` or `payments` outside two adapter files: `fund/infra/wallet_client.py` and `fund/infra/payment_orchestrator.py` (both in-process today, meant to become HTTP clients).
- Business errors are `AppError` subclasses (`core/errors.py`). Body shape: `{"error": {"code", "message", "details", "request_id"}}`.
- Logs go through `emit()` in `shared_kernel/logging.py`.
- Amounts are integers in minor units, wrapped in a `Money` value object.
- Not strict in practice: `ops/maintenance.py` and `fund/infra/payment_orchestrator.py` import `payments/presentation/deps.py` to get the processor registry. The graph reports no import cycles (`graphify-out/GRAPH_REPORT.md`).
- **The layer rules are now checked automatically (ticket 155, standard section 9).** `ruff check .` (config in `pyproject.toml`: banned imports `sqlalchemy`/`redis`/`httpx`/`requests`/`fastapi` outside `infra`, `presentation`, `core`, `ops`, `main.py`; complexity 15; bare except; print; unused imports) and `tests/test_architecture.py` (static, no Postgres: domain framework-free, `application` does not import `infra`/`presentation`, `infra` does not import a `presentation`, settings read only by `core`/`infra`/`presentation`/`ops`/`main.py`, no file over 800 lines). Today's violations are frozen in the `per-file-ignores` baseline of `pyproject.toml` and in `tests/architecture_baseline.txt`; a new violation fails, and a fixed one must be removed from the list.

### Request correlation (standard section 10, ticket 176)
| # | Piece | Where |
|---|---|---|
| P1 | Incoming ids: `X-Request-ID` (alias `X-Correlation-ID` only if absent), regex `[A-Za-z0-9._-]{1,128}` else generated, W3C `traceparent` extracted, header on every response incl. 500 | `core/observability/middleware.py` |
| P2 | One ContextVar, reset in `finally` | `core/observability/context.py` |
| P3 | §4.1 JSON on the root logger; one access line `http.request.completed` / `.failed`; uvicorn access log off (`logging.getLogger("uvicorn.access").disabled` + `--no-access-log`) | `shared_kernel/logging.py`, `core/observability/middleware.py`, `docker-entrypoint.sh` |
| P4 | Every httpx client sends `X-Request-ID`, tracing on or off (`install_request_id_propagation`, allow-list hook `_propagate_to`); `traceparent` when tracing is on | `core/observability/tracing.py` |
| P5 | Ids captured with the outbox row (`capture_context`), restored by the sender (`processing_context` in `payments/infra/callback_delivery.py`); each worker run binds `worker-<hex>` (`worker_cycle`) | `core/observability/async_context.py`, `core/observability/worker.py` |
| P6 | OTLP HTTP/protobuf, empty endpoint = off, ParentBased ratio, span URLs cleaned | `core/observability/tracing.py` |

Domain and application read no headers, ContextVars or OpenTelemetry: checked by `tests/test_architecture.py` (rules `domain-reads-telemetry`, `application-reads-telemetry`, 0 today).

## 5. Main flows
1. **Create a PaymentIntent (module → DiddiPay)** — `POST /payfund/v1/payment-intents`: `payments/presentation/routers.py` (`create_payment_intent`) → auth `get_payment_intent_writer` (`payments/presentation/deps.py`) → return URL resolved by `payments/presentation/checkout_return.py` → `PaymentUseCases.create` (`payments/application/use_cases.py`): idempotency lookup, processor chosen by `ProcessorRegistry.select` (`payments/application/processor_router.py`), intent + attempt committed, **then** the provider is called → response carries `status` and `next_action`.
2. **Provider confirms** — `POST /payfund/v1/webhooks/{processor}/{payments|deposits|refunds|payouts}` (one generic handler in `payments/presentation/webhook_router.py`; aliases `/payfund/v1/payments/webhooks/{paystack,cinetpay}` and root `/webhooks/pawapay/*`; adapter resolved through `WebhookProcessorResolverDep`; CinetPay's stored notify-token lookup is done by `PaymentWebhookUseCases.process` via `AttemptBoundWebhookPort`) → signature checked inside the processor adapter on raw bytes → `PaymentWebhookUseCases.process_event` (`payments/application/webhooks.py`): inbox row in `payments.provider_events`, amount/currency check, state change → `record_payment_success` (`payments/application/success.py`) writes the `payment.succeeded` outbox row and the `capture` journal.
3. **Tell the owning module** — `payment-worker` loop (`ops/__main__.py`) → `deliver_payment_events` (`ops/maintenance.py`) → `PaymentEventDeliveryUseCases.run` (`payments/application/deliveries.py`) claims rows from `payments.outbox_events` → `HttpSignedCallbackSender` or `RedisStreamEventSender` (`payments/infra/callback_delivery.py`). Retry with backoff, `dead_letter` after 10 attempts (`PaymentOutboxRepository.failed`).
4. **Repair lost webhooks** — same worker loop → `reconcile_pending_payment_intents` and `reconcile_pending_payouts` (`ops/maintenance.py`) → `payments/application/reconciliation.py`, `PayoutUseCases.reconcile` (`payments/application/payouts.py`). Only attempts older than 300 s are re-checked with the provider.
   - Tickets 226 / 022: cancelled or failed attempts created less than 2 h ago (`CLOSED_RECHECK_WINDOW`) are re-checked too, at most every 5 min; a provider-confirmed success (amount and currency checked) reopens the intent as `succeeded` (allowed transitions: intent `cancelled -> succeeded`, attempt `cancelled|failed -> succeeded`). Paystack `abandoned` means still waiting; after 60 min (`PAYMENT_PAGE_LIFETIME`) the attempt fails with `PAYMENT_PAGE_EXPIRED`. Same for a PawaPay page never paid (deposit "not found", `provider_status` `page_not_yet_completed`, ticket 606). Stable `failure_reason` mapping: `payments/domain/failure_reasons.py` (ticket 228).
   - Ticket 656 (human decision 2026-12-17): payments are instant, so a waiting attempt is checked with its provider only inside 2 h after creation (`VERIFICATION_WINDOW`), on a schedule by age (`VERIFICATION_SCHEDULE`): every minute up to 5 min, every 10 min up to 30 min, then every 30 min. Every check moves `updated_at`, so a non-final answer (e.g. CinetPay 422 -> `unknown`) never loops. At 2 h the attempt fails without a provider call: `failure_code` `PAYMENT_VERIFICATION_TIMEOUT` (`failure_reason` `expired`), module gets `payment.failed`, the worker logs `payment.verification.timed_out` (error) and counts metric outcome `timed_out` (alert `DiddiPayPaymentVerificationTimedOut`). Support checks with the provider and settles by hand. A late provider webhook can still turn it `succeeded`. Payouts and refunds are not covered yet.
   - Ticket 615: a provider that refuses the check (`ProcessorRequestRejected`, e.g. bad credentials) leaves the attempt, payout or refund as it is and the batch goes on; the attempt is re-checked after 5 min. The worker (`ops/__main__.py`, `_worker_step`) runs each step in its own guard, so events are still delivered when a step fails; the heartbeat then reports unhealthy.
5. **Payout** — `POST /payfund/v1/payouts` (`payments/presentation/payout_router.py`) → `PayoutUseCases` computes DiddiPay's fee from `PAYMENT_PAYOUT_FEES` (`payments/domain/payout_fees.py`, ticket 419; quote: `GET /payouts/fee-quote`) → provider adapter gets the net amount → status events `payout.<status>` enqueued in the same outbox → on success, journals `payout` (gross: `module_payable` → `processor_balance`) and `payout_fee` (`processor_balance` → `payout_fee_revenue`) through `PayoutAccountingService` (`payments/application/accounting.py`).
6. **Legacy wallet operation** — `/payfund/v1/wallet/*` (`wallet/presentation/routers.py`) → user JWT (`wallet/presentation/deps.py`) → `WalletUseCases` (`wallet/application/use_cases.py`) → `LedgerService` (`wallet/application/ledger.py`) → `wallet/infra/repositories.py`. Deposits/withdrawals go through `wallet/infra/gateways.py` (selected by `PAYMENT_GATEWAY_MODE`). The wallet account is created on the first `GET /wallet/balance` (`compte_de`).
7. **DiddiFund external investment** — `POST /payfund/v1/fund/campaigns/{id}/invest/payment` (`fund/presentation/routers.py`) → `FundPaymentUseCases` → `InProcessPaymentOrchestrator` creates a PaymentIntent with `client_id="diddifund"` → the result comes back as a signed DiddiPay callback on `POST /payfund/v1/fund/payments/webhooks/diddipay` (`apply_event`, dedupe in `fund.payment_event_inbox`).

## 6. Data
- One PostgreSQL database, owned only by this repo. Three schemas managed by Alembic: `wallet`, `fund`, `payments` (`alembic/env.py`, `include_object`).
- Main tables (from `__tablename__` in each `infra/models.py`):
  - payments: `payment_intents`, `payment_attempts`, `provider_events` (webhook inbox), `refunds`, `payouts`, `outbox_events`, `financial_journals`, `financial_entries`, `backoffice_commands`, `support_refund_actions`.
  - wallet: `accounts`, `ledger_entries`, `transactions`, `gateway_accounts`, `exchange_rates`, `currency_conversions`, `user_phones`, `kyc_documents`, `transaction_pins`, `transaction_pin_recovery_codes`, `consumed_step_up_proofs`, `transfer_otp_challenges`, `pin_recovery_audits`, `outbox_events`, `webhook_inbox_events`, `reconciliation_logs`.
  - fund: `campaigns`, `investments`, `loans`, `repayment_schedule`, `loan_status_history`, `payment_orders`, `payment_event_inbox`.
- `wallet.outbox_events` and `payments.outbox_events` are two different tables with the same name.
- Migrations: `alembic/versions/`. The DB URL comes from `DATABASE_URL` through settings (`alembic/env.py`), not from `alembic.ini`.
- At container start `docker-entrypoint.sh` runs `alembic upgrade head`. Special case: if `wallet.accounts` exists but `alembic_version` does not, it only stamps `head`.
- Redis: no durable business data. Pub/Sub channel `EVENT_BUS_CHANNEL` and, if enabled, the stream `PAYMENT_REDIS_STREAM`.
- Ledger rows are never updated or deleted (`README.md`, "Conventions").

## 7. Run and test
Commands are taken from `README.md`, `docker-compose.yml` and `tests_live/README.md`. They were not executed during this check.

```bash
pip install -e ".[dev]"

# Everything in Docker (API on host port APP_PORT, default 48213)
docker compose up -d --build

# Or: dependencies in Docker (Postgres host port 54329, Redis 61780), API local
docker compose up -d db redis
alembic upgrade head
uvicorn payfund_app.main:app --reload --host 0.0.0.0 --port 48213

# Payment worker (reconciliation + callbacks to modules)
python -m payfund_app.ops payment-worker
python -m payfund_app.ops maintain-payment-intents     # one cycle

# Tests (need the payfund_test database)
docker exec payfund-db psql -U payfund -d payfund -c "CREATE DATABASE payfund_test"
pytest

# Black-box tests against a deployed instance
pytest tests_live/ -v

# Regenerate the OpenAPI snapshot after any HTTP change
python scripts/generate_openapi.py
```
- Interactive docs: `/payfund/v1/docs`. OpenAPI: `/payfund/v1/openapi.json`.
- `tests/conftest.py` forces `PAYMENT_GATEWAY_MODE=stub`, `PAYMENT_PROCESSOR_MODE=sandbox`, test service keys, and an in-memory event bus. It migrates `payfund_test` with Alembic. Whether pure domain tests run without Postgres is not verified.
- `tests/test_openapi_snapshot.py` fails when `docs/api/openapi.json` is not regenerated. `tests/test_migration_contract.py` fails when models and migrations drift.
- Compose with provider profiles: `docker compose --env-file .env.general --env-file .env.<provider> up -d --build` (`README.md`).

## 8. Critical zones — ask before editing (proposed — human to confirm)
| Path | Why it is critical | What breaks if changed wrongly |
|---|---|---|
| `payfund_app/core/security.py` | Verifies DiddiFreeID user, service and step-up JWTs (RS256, JWKS, issuer, audience, client id, scope). | Every user and S2S call fails, or unauthorised callers move money. |
| `payfund_app/modules/payments/presentation/deps.py` | S2S auth of PaymentIntent/Payout routes, legacy `X-Service-Key` fallback, processor registry build. | Modules get 401, or a wrong provider is used for new payments. |
| `payfund_app/modules/payments/application/` (`use_cases.py`, `webhooks.py`, `success.py`, `refunds.py`, `payouts.py`, `reconciliation.py`, `accounting.py`) | Money state machine, idempotency, amount checks, journal postings. | Double capture, lost payments, wrong refunds or payouts. |
| `payfund_app/modules/payments/infra/*_processor.py` | Provider calls and provider webhook signature checks. | Forged provider callbacks accepted; real money sent twice. |
| `payfund_app/modules/payments/infra/callback_delivery.py`, `application/deliveries.py` | Envelope, HMAC signature and headers of events sent to DiddiGo, DiddiSend, DiddiFood, DiddiFund. | All consuming modules reject callbacks; payments stay pending on their side. |
| `payfund_app/modules/payments/infra/models.py`, `repositories.py` | Money tables, outbox claim/lease, journal uniqueness. `PaymentIntentRepository` is a graph god node (54 edges). | Duplicate events, ledger corruption. |
| `payfund_app/modules/payments/domain/entities.py` | `PaymentIntent` (69 edges), status enums, allowed transitions. Status strings are part of the API. | Every consumer's status parsing. |
| `payfund_app/modules/wallet/application/use_cases.py`, `ledger.py`, `wallet/domain/money.py` | `WalletUseCases` (124 edges, top god node), double-entry ledger, `Money` (93 edges). | User balances wrong; DiddiFund invest/repay breaks (it uses the wallet port). |
| `payfund_app/modules/fund/presentation/routers.py` (`diddipay_event`), `fund/infra/callback_security.py`, `fund/application/payment_use_cases.py` | Receives signed DiddiPay events and credits investments. | Investments credited twice or never. |
| `alembic/versions/`, `alembic/env.py`, `docker-entrypoint.sh` | Schema history; migrations run automatically at container start, with a stamp-only branch. | A bad migration blocks startup or damages money tables. |
| `payfund_app/core/config.py`, `payfund_app/core/production_readiness.py` | All env var names (`get_settings()` has 101 edges) and the fail-closed production guard. | A renamed field silently drops a deployed variable; production refuses to start or starts unsafe. |
| `payfund_app/main.py`, `payfund_app/core/errors.py` | Router mounts and the `/payfund/v1` prefix; error body shape (`AppError`, 57 edges). | Paths and error parsing change for every consumer. |
| `docker-compose.yml`, `Dockerfile` | Portainer stack source (branch `main`); env var pass-through list. | Staging deployment fails or a variable never reaches the container. |
| `docs/api/openapi.json`, `docs/manifests/diddipay-backoffice-v1.json` | Published contract and backoffice manifest. `openapi.json` is generated: regenerate, do not hand-edit. | Contract drift; DiddiAdmin commands break. |

An agent must NOT edit these without `critical_approved: yes` in the ticket (see `coord/PROTOCOL.md`).

## 9. Known debt and traps
- **Two payment stacks side by side.** Legacy wallet deposits use `PAYMENT_GATEWAY_MODE` and `wallet/infra/gateways.py`. PaymentIntent uses `PAYMENT_PROCESSOR_MODE` and `payments/infra/*_processor.py`. PawaPay and Paystack have an adapter in each. Do not mix them up.
- **Two `Money` classes**: `wallet/domain/money.py` and `payments/domain/entities.py`.
- **Two outbox tables and two transports**: wallet outbox → Redis Pub/Sub bus; payments outbox → signed HTTP callback or Redis Stream.
- **Production guard only allows Paystack.** With `DEPLOYMENT_ENVIRONMENT=production`, startup fails unless `PAYMENT_PROCESSOR_MODE=paystack` with live keys, legacy fallbacks off, explicit CORS, etc. (`core/production_readiness.py`). `/ready` also returns 503 in that case.
- **Only success is pushed.** `payment.succeeded` is the only PaymentIntent event enqueued. Failed or cancelled intents are not pushed; modules must read `GET /payment-intents/{id}`.
- **Legacy auth still on by default**: `PAYMENT_SERVICE_KEY_FALLBACK_ENABLED=true` (`X-Service-Key`) and `PAYMENT_CALLBACK_URL_FALLBACK_ENABLED=true` (raw `callback_url`).
- **`PAYMENT_CALLBACK_ALLOWLIST` is not passed by `docker-compose.yml`.** The setting exists in `core/config.py` but the compose file does not forward it, so setting it in Portainer has no effect. Without an allowlist a legacy `callback_url` is accepted and only logged (`payment.callback.unvalidated`).
- **User access tokens are not checked for issuer or audience** (`decode_access_token`, intentional, see docstring). Service and step-up tokens are.
- **The JWKS client is a module-level singleton** in `core/security.py`; tests replace dependencies instead.
- **Legacy root alias `/webhooks/pawapay/*`** (no `/payfund/v1`) is still mounted. On 2026-11-28 the staging deposit callback matched the generic route `/webhooks/{processor_name}/{kind_segment}`, which only exists under `/payfund/v1`, so the PawaPay dashboard calls the canonical URL. Refund/payout callback paths not observed yet. The logged `http.route` is the matched template without the prefix: a callback on the alias logs `/webhooks/pawapay/{kind_segment}`.
- **PawaPay callback signature is optional** unless `PAWAPAY_CALLBACK_SIGNATURE_REQUIRED=true`.
- **Old names kept on purpose**: `reconcile_paystack_deposit` and `/wallet/ops/paystack/*` now work for any processor (`ops/maintenance.py`).
- **CLI admin check is nominal**: `python -m payfund_app.ops` builds a fake admin user from `--admin-role` (default `admin`). Shell access is the real gate.
- **Sandbox processor reports success without a real provider** (`SIMULATED_PROCESSOR_NAMES`). Fine for local/test only.
- **Migrations at start assume a single replica** (comment in `docker-entrypoint.sh`).
- **Unused event names**: `payment.completed` is published; `loan.disbursed`, `campaign.closed` and `user.role_changed` are declared in `shared_kernel/events/types.py` but never used.
- **Scoring is a fixed rate** (`fund/infra/scoring.py`, `DEFAULT_INTEREST_RATE`); no scoring service exists.
- **Default `QR_SIGNING_SECRET` is a placeholder** in code and compose; QR codes signed with it can be forged.
- **Docs are partly legacy**: `DiddiPay_DiddiFund_Architecture.md` and `DiddiPay_DiddiFund_Contrat_API.md` describe the old wallet-first design (`README.md`). `README.md` lists 16 deliberate gaps against those documents.
- No CI workflow (`.github/`) exists in this repo.

## 10. Graph
`graphify-out/GRAPH_REPORT.md` = overview. Ask the graph instead of re-reading files:
`graphify query "<question>"`, `graphify explain "<Symbol>"`, `graphify path "A" "B"`.
The graph was built from commit `8156e1be`. God nodes: `WalletUseCases`, `get_settings()`, `Money`, `AccountRepository`, `PaymentIntent`, `AppError`, `PaymentIntentRepository`.
