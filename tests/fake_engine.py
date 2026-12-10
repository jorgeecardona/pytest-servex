"""A stand-in for ``Engine`` that answers from a function and records every request."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from types import TracebackType
from typing import Any, Self

import pytest

from pytest_servex import lifecycle

type Handler = Callable[[str, str], Any]


@dataclass
class FakeEngine:
    """Answers ``call`` with ``handler(method, path)`` and keeps the requests in ``calls``."""

    handler: Handler
    calls: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        return None

    def call(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, str] | None = None,
        body: object = None,
    ) -> Any:
        self.calls.append((method, path))
        return self.handler(method, path)

    def stream_json(self, method: str, path: str, *, query: Mapping[str, str]) -> Iterator[Any]:
        self.calls.append((method, path))
        self.handler(method, path)
        return iter(())


def use_fake_engine(monkeypatch: pytest.MonkeyPatch, handler: Handler) -> FakeEngine:
    """Make ``lifecycle`` open ``FakeEngine(handler)`` instead of a Docker connection."""
    fake = FakeEngine(handler)
    monkeypatch.setattr(lifecycle, "Engine", lambda: fake)
    return fake
