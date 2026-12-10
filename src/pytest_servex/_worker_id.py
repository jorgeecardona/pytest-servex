"""The ``worker_id`` fixture of a serial run. Registered only when no parallel plugin has one.

It is a module-level function: pytest 10 removes session fixtures defined as instance
methods (#12).
"""

from __future__ import annotations

import pytest


@pytest.fixture(scope="session")
def worker_id() -> str:
    """The worker name; always ``"main"`` in a serial run without a parallel plugin."""
    return "main"
