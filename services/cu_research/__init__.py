"""Offline multi-screen navigation experiments on synthetic, read-only workstations."""

from services.cu_sandbox.ledger import Refused


class ReaderUnavailable(Refused):
    """The local recognition service can be retried from the same read-only checkpoint."""
