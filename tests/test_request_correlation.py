"""Ticket 176 (standard section 10): request_id follows outgoing calls and worker runs."""

import asyncio
import logging
import re
from pathlib import Path

import httpx

from payfund_app.core.observability.context import (
    bind_request_id,
    get_request_id,
    reset_request_id,
)
from payfund_app.core.observability.tracing import install_request_id_propagation
from payfund_app.core.observability.worker import worker_cycle

REQUEST_ID = re.compile(r"^[A-Za-z0-9._-]{1,128}$")


def _sent_headers(client_factory):
    seen = []

    def handler(request):
        seen.append(request.headers)
        return httpx.Response(200)

    with client_factory(httpx.MockTransport(handler)) as client:
        client.get("https://provider.example.test/v1/thing")
    return seen[0]


def test_outgoing_call_carries_request_id_with_tracing_off():
    # No tracer provider is configured in tests: this is the "tracing off" case.
    install_request_id_propagation()
    token = bind_request_id("req-outgoing-1")
    try:
        headers = _sent_headers(lambda transport: httpx.Client(transport=transport))
    finally:
        reset_request_id(token)

    assert headers["x-request-id"] == "req-outgoing-1"


def test_caller_set_request_id_is_kept():
    install_request_id_propagation()
    token = bind_request_id("req-bound")
    try:
        headers = _sent_headers(
            lambda transport: httpx.Client(
                transport=transport, headers={"X-Request-ID": "req-explicit"}
            )
        )
    finally:
        reset_request_id(token)

    assert headers["x-request-id"] == "req-explicit"


def test_no_bound_id_sends_no_header():
    install_request_id_propagation()
    assert get_request_id() is None

    headers = _sent_headers(lambda transport: httpx.Client(transport=transport))

    assert "x-request-id" not in headers


def test_async_client_carries_request_id():
    install_request_id_propagation()
    seen = []

    async def handler(request):
        seen.append(request.headers)
        return httpx.Response(200)

    async def call():
        token = bind_request_id("req-async-1")
        try:
            async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
                await client.get("https://provider.example.test/v1/thing")
        finally:
            reset_request_id(token)

    asyncio.run(call())

    assert seen[0]["x-request-id"] == "req-async-1"


def test_install_is_idempotent():
    install_request_id_propagation()
    install_request_id_propagation()
    client = httpx.Client()
    try:
        assert len(client.event_hooks["request"]) == 1
    finally:
        client.close()


def test_worker_run_gets_its_own_execution_id_and_resets():
    seen = []
    with worker_cycle("test_cycle"):
        seen.append(get_request_id())
    with worker_cycle("test_cycle"):
        seen.append(get_request_id())

    assert all(value and value.startswith("worker-") and REQUEST_ID.match(value) for value in seen)
    assert seen[0] != seen[1]
    assert get_request_id() is None


def test_uvicorn_access_log_is_off():
    from payfund_app.shared_kernel.infra.logging import configure_logging

    configure_logging()

    assert logging.getLogger("uvicorn.access").disabled is True
    entrypoint = (Path(__file__).resolve().parent.parent / "docker-entrypoint.sh").read_text()
    assert "--no-access-log" in entrypoint
