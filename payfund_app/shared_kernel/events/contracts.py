"""Pure event-bus contracts (standard section 9, rules 14/15; ticket 210).

No transport here: the Redis and in-memory buses live in `shared_kernel/infra/events/bus.py`.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any, Protocol

from payfund_app.shared_kernel.events.types import Event

Handler = Callable[[dict[str, Any]], None]


class EventBusPort(Protocol):
    def publish(self, event: Event) -> None: ...
    def subscribe(self, event_name: str, handler: Handler) -> None: ...
