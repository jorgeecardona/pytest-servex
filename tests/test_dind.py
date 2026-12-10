"""A real Docker daemon over ``tcp://``: the ``dind-tls`` and ``dind-plain`` CI jobs (#4).

These tests run only when ``DOCKER_HOST`` is ``tcp://``, which is a ``docker:dind`` service
in GitLab CI. They do not skip when the daemon is unreachable: in those jobs that is a failure.
"""

from __future__ import annotations

import http.client
import os
from dataclasses import replace
from urllib.parse import urlsplit

import pytest

from pytest_servex import Container, NotFound, ServexError, http_ready, running
from pytest_servex._engine import Engine

DOCKER_HOST = os.environ.get("DOCKER_HOST", "")
TLS = bool(os.environ.get("DOCKER_TLS_VERIFY"))

pytestmark = pytest.mark.skipif(
    not DOCKER_HOST.startswith("tcp://"),
    reason="needs a tcp:// DOCKER_HOST (a docker:dind service); runs in the dind CI jobs",
)
tls_only = pytest.mark.skipif(not TLS, reason="DOCKER_TLS_VERIFY is not set: the plain HTTP job")
plain_only = pytest.mark.skipif(TLS, reason="DOCKER_TLS_VERIFY is set: the TLS job")


@tls_only
def test_api_connection_uses_verified_tls() -> None:
    with Engine() as engine:
        assert engine.host.tls is not None
        assert engine.host.tls.verify
        version = engine.call("GET", "/version")
        assert engine.tls_version in {"TLSv1.2", "TLSv1.3"}
    assert version["ApiVersion"]


@tls_only
def test_plain_http_to_the_tls_daemon_does_not_succeed() -> None:
    with Engine() as engine:
        plain = replace(engine.host, tls=None)
    with (
        pytest.raises((ServexError, OSError, http.client.HTTPException)),
        Engine(plain, timeout=10) as engine,
    ):
        engine.call("GET", "/version")


@plain_only
def test_api_connection_is_plain_http() -> None:
    with Engine() as engine:
        assert engine.host.tls is None
        version = engine.call("GET", "/version")
        assert engine.tls_version is None
    assert version["ApiVersion"]


def test_container_starts_is_reached_and_is_removed() -> None:
    web = Container(
        image="alpine:3",
        command=(
            "sh",
            "-c",
            "while true; do printf 'HTTP/1.0 404 Not Found\\r\\n\\r\\n' | nc -l -p 8080; done",
        ),
        ports=(8080,),
        ready=http_ready(8080),  # passes only if this process reaches the published port
    )
    with running(web, timeout=120) as started:
        endpoint = started.endpoint(8080)
        expected = os.environ.get("SERVEX_HOST") or urlsplit(DOCKER_HOST).hostname
        assert endpoint.host == expected  # the dind host, not 127.0.0.1
        assert endpoint.port > 0
        with Engine() as engine:
            assert engine.call("GET", f"/containers/{started.id}/json")["State"]["Running"]
    with Engine() as engine, pytest.raises(NotFound):
        engine.call("GET", f"/containers/{started.id}/json")
