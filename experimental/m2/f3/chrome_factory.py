"""Explicit opt-in entry point for the local Chrome/CDP adapter.

The existing ``factory.create_browser`` remains the synthetic-only factory.
This separate helper never launches a process and does not register Chrome as
a default provider.
"""

from .chrome_cdp import ChromeCdpAdapter, ChromeCdpConfig


def attach_local_chrome(config: ChromeCdpConfig) -> ChromeCdpAdapter:
    """Create a client for one explicitly configured 127.0.0.1 CDP port."""

    return ChromeCdpAdapter(config)
