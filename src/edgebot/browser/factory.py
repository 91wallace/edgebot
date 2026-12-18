"""Fixed mock-only factory; real providers are intentionally not registered."""

from .contracts import ScenarioCatalog
from .coordinator import F3Coordinator


def create_browser(catalog: ScenarioCatalog, scenario_id: str, *, timeout_ms: int = 1000) -> F3Coordinator:
    """Construct the only available F3 provider: the deterministic simulator."""
    return F3Coordinator(catalog, scenario_id, timeout_ms=timeout_ms)
