"""DiddiFund application errors (ticket 211)."""


class FundPersistenceConflict(Exception):
    """A uniqueness rule rejected a write (for example a reused idempotency key)."""
