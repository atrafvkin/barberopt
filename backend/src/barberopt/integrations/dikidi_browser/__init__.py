"""Read-only browser adapter with an isolated, manually authorized profile."""

from .session import BrowserAuthRequired, BrowserTemporaryError, BrowserWorkerError
from .worker import BrowserMetrics, BrowserResult, collect, collect_measured

__all__ = [
    "BrowserAuthRequired",
    "BrowserMetrics",
    "BrowserResult",
    "BrowserTemporaryError",
    "BrowserWorkerError",
    "collect",
    "collect_measured",
]
