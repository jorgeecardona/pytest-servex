"""A stand-in for ``Engine`` that answers from a function and records every request."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from types import TracebackType
from typing import Any, Self

import pytest

from pytest_servex import lifecycle
from pytest_servex._engine import DockerHost

type Handler = Callable[[str, str], Any]


@dataclass(frozen=True)
class Request:
    """One request the code under test sent, with its query and JSON body."""

    method: str
    path: str
    query: Mapping[str, str]
    body: Any = None


@dataclass
class FakeEngine:
    """Answers ``call`` with ``handler(method, path)`` and keeps the requests.

    ``calls`` has the method and path of each request, ``requests`` also the query and body.
    """

    handler: Handler
    calls: list[tuple[str, str]] = field(default_factory=list[tuple[str, str]])
    requests: list[Request] = field(default_factory=list[Request])
    host: DockerHost = field(default_factory=lambda: DockerHost.from_env(None))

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
        self.requests.append(Request(method, path, dict(query or {}), body))
        return self.handler(method, path)

    def stream_json(self, method: str, path: str, *, query: Mapping[str, str]) -> Iterator[Any]:
        self.calls.append((method, path))
        self.requests.append(Request(method, path, dict(query)))
        self.handler(method, path)
        return iter(())


def use_fake_engine(monkeypatch: pytest.MonkeyPatch, handler: Handler) -> FakeEngine:
    """Make ``lifecycle`` open ``FakeEngine(handler)`` instead of a Docker connection."""
    fake = FakeEngine(handler)
    monkeypatch.setattr(lifecycle, "Engine", lambda: fake)
    return fake
