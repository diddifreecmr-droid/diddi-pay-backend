"""Compatibility path (ticket 210). Import from `shared_kernel.events.contracts` (port) or
`shared_kernel.infra.events.bus` (Redis / in-memory buses). Remove after one release."""

from payfund_app.shared_kernel.events.contracts import EventBusPort, Handler
from payfund_app.shared_kernel.infra.events.bus import (
    InMemoryEventBus,
    RedisEventBus,
    get_bus,
    set_bus,
)

__all__ = ["EventBusPort", "Handler", "InMemoryEventBus", "RedisEventBus", "get_bus", "set_bus"]
