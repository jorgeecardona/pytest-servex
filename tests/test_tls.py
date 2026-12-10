"""TLS to the Docker API (#4): a local server that requires a client certificate, no Docker."""

from __future__ import annotations

import http.client
import shutil
import socket
import ssl
from dataclasses import dataclass, replace
from pathlib import Path

import pytest

from pytest_servex import DockerUnavailable, TLSConfigError
from pytest_servex._engine import DockerHost, Engine, TLSSettings
from tests import tls_server

pytestmark = pytest.mark.skipif(tls_server.OPENSSL is None, reason="needs the openssl CLI")

NAMES = "DNS:localhost,IP:127.0.0.1"


@dataclass(frozen=True)
class Certificates:
    """Directories of ``ca.pem``, ``cert.pem`` and ``key.pem``, one per role."""

    server: Path
    client: Path
    server_other_name: Path  # same authority, but the certificate names another host
    client_other_authority: Path  # signed by an authority the server does not trust
    client_wrong_ca: Path  # a good client certificate, with another authority as ca.pem


@pytest.fixture(scope="session")
def certs(tmp_path_factory: pytest.TempPathFactory) -> Certificates:
    root = tmp_path_factory.mktemp("tls")
    good = tls_server.make_authority(root / "good", "servex test CA")
    other = tls_server.make_authority(root / "other", "another CA")
    client = tls_server.issue(good, root / "client", "client")
    wrong_ca = root / "client-wrong-ca"
    shutil.copytree(client, wrong_ca)
    shutil.copy(other.certificate, wrong_ca / "ca.pem")
    return Certificates(
        server=tls_server.issue(good, root / "server", "server", NAMES),
        client=client,
        server_other_name=tls_server.issue(good, root / "named", "server", "DNS:other.example"),
        client_other_authority=tls_server.issue(other, root / "client-other", "client"),
        client_wrong_ca=wrong_ca,
    )


def _environ(port: int, directory: Path, **more: str) -> dict[str, str]:
    return {
        "DOCKER_HOST": f"tcp://127.0.0.1:{port}",
        "DOCKER_TLS_VERIFY": "1",
        "DOCKER_CERT_PATH": str(directory),
        **more,
    }


def _ping(host: DockerHost) -> tuple[bytes, str | None]:
    with Engine(host, timeout=5) as engine:
        body = engine.raw("GET", "/_ping", query={})
        return body, engine.tls_version


def _ping_without_certificate(port: int, ca: Path) -> bytes:
    context = ssl.create_default_context(cafile=str(ca))
    with (
        socket.create_connection(("127.0.0.1", port), timeout=5) as raw,
        context.wrap_socket(raw, server_hostname="127.0.0.1") as tls,
    ):
        tls.sendall(b"GET /v1.41/_ping HTTP/1.1\r\nHost: x\r\n\r\n")
        answer = tls.recv(100)
    if not answer:
        raise ConnectionResetError("closed")
    return answer


def test_mutual_tls_with_the_right_files(certs: Certificates) -> None:
    with tls_server.serving(certs.server) as port:
        host = DockerHost.from_environ(_environ(port, certs.client))
        assert host.tls == TLSSettings(
            ca=certs.client / "ca.pem",
            cert=certs.client / "cert.pem",
            key=certs.client / "key.pem",
            verify=True,
        )
        body, version = _ping(host)
        assert body == b"OK"
        assert version in {"TLSv1.2", "TLSv1.3"}
        by_name = DockerHost.from_environ(
            _environ(port, certs.client, DOCKER_HOST=f"tcp://localhost:{port}")
        )
        assert _ping(by_name)[0] == b"OK"


def test_engine_reads_the_variables_from_the_environment(
    certs: Certificates, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("DOCKER_TLS", raising=False)
    monkeypatch.delenv("SERVEX_HOST", raising=False)
    with tls_server.serving(certs.server) as port:
        for name, value in _environ(port, certs.client).items():
            monkeypatch.setenv(name, value)
        with Engine(timeout=5) as engine:
            assert engine.tls_version is None  # nothing is open before the first request
            assert engine.raw("GET", "/_ping", query={}) == b"OK"
            assert engine.tls_version is not None
            assert engine.host.published_host == "127.0.0.1"


def test_server_certificate_from_another_authority_is_refused(certs: Certificates) -> None:
    with tls_server.serving(certs.server) as port:
        host = DockerHost.from_environ(_environ(port, certs.client_wrong_ca))
        with pytest.raises(DockerUnavailable, match="certificate verify failed"):
            _ping(host)


def test_server_certificate_for_another_host_name_is_refused(certs: Certificates) -> None:
    with tls_server.serving(certs.server_other_name) as port:
        host = DockerHost.from_environ(_environ(port, certs.client))
        with pytest.raises(DockerUnavailable, match=r"certificate verify failed.*mismatch"):
            _ping(host)


def test_server_refuses_a_client_without_a_trusted_certificate(certs: Certificates) -> None:
    with tls_server.serving(certs.server) as port:
        # No certificate at all: plain ssl, because TLSSettings always has one.
        with pytest.raises(OSError, match=r"(?i)certificate required|reset|closed|EOF"):
            _ping_without_certificate(port, certs.client / "ca.pem")
        # A certificate from an authority the server does not trust.
        settings = TLSSettings.from_environ(_environ(port, certs.client_other_authority))
        assert settings is not None
        untrusted = replace(settings, ca=certs.client / "ca.pem")
        with pytest.raises(ConnectionError):
            _ping(DockerHost("tcp", "127.0.0.1", port, "127.0.0.1", untrusted))


def test_plain_http_to_a_tls_server_does_not_succeed(certs: Certificates) -> None:
    with tls_server.serving(certs.server) as port:
        plain = DockerHost.from_environ({"DOCKER_HOST": f"tcp://127.0.0.1:{port}"})
        assert plain.tls is None
        with pytest.raises((OSError, http.client.HTTPException)):  # never b"OK"
            _ping(plain)


@pytest.mark.parametrize("missing", ["ca.pem", "cert.pem", "key.pem"])
def test_missing_file_is_a_named_error(certs: Certificates, tmp_path: Path, missing: str) -> None:
    directory = tmp_path / "certs"
    shutil.copytree(certs.client, directory)
    (directory / missing).unlink()
    with pytest.raises(TLSConfigError) as caught:
        DockerHost.from_environ(_environ(2376, directory))
    message = str(caught.value)
    assert "DOCKER_TLS_VERIFY is set" in message
    assert str(directory / missing) in message
    assert "DOCKER_CERT_PATH" in message
    assert isinstance(caught.value, ValueError)


def test_unreadable_certificate_is_a_named_error(certs: Certificates, tmp_path: Path) -> None:
    directory = tmp_path / "certs"
    shutil.copytree(certs.client, directory)
    (directory / "cert.pem").write_text("not a certificate\n")
    host = DockerHost.from_environ(_environ(2376, directory))
    with pytest.raises(TLSConfigError, match="cannot load the Docker TLS files"):
        Engine(host)


def test_any_non_empty_tls_verify_turns_tls_on(certs: Certificates) -> None:
    for value in ("0", "false", "yes"):
        settings = TLSSettings.from_environ(_environ(1, certs.client, DOCKER_TLS_VERIFY=value))
        assert settings is not None
        assert settings.verify


@pytest.mark.parametrize(
    "environ",
    [
        {"DOCKER_HOST": "tcp://docker:2376"},  # the port alone never means TLS
        {"DOCKER_HOST": "tcp://docker:2376", "DOCKER_TLS_VERIFY": "", "DOCKER_TLS": ""},
        {"DOCKER_HOST": "tcp://docker:2376", "DOCKER_CERT_PATH": "/nonexistent"},
    ],
)
def test_tcp_without_tls_variables_stays_plain_http(environ: dict[str, str]) -> None:
    assert DockerHost.from_environ(environ) == DockerHost("tcp", "docker", 2376, "docker", None)


def test_plain_http_still_works() -> None:
    with tls_server.serving(None) as port:
        host = DockerHost.from_environ({"DOCKER_HOST": f"tcp://127.0.0.1:{port}"})
        assert _ping(host) == (b"OK", None)


@pytest.mark.parametrize("docker_host", [None, "unix:///run/docker.sock"])
def test_tls_variables_are_ignored_for_a_unix_socket(docker_host: str | None) -> None:
    environ = {"DOCKER_TLS_VERIFY": "1", "DOCKER_CERT_PATH": "/nonexistent"}
    if docker_host:
        environ["DOCKER_HOST"] = docker_host
    host = DockerHost.from_environ(environ)  # no error for the missing files
    assert (host.kind, host.tls) == ("unix", None)


def test_cert_path_defaults_to_docker_config_then_home(
    certs: Certificates, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    environ = {"DOCKER_HOST": "tcp://docker:2376", "DOCKER_TLS_VERIFY": "1"}
    with pytest.raises(TLSConfigError, match=r"\.docker/ca\.pem is missing"):
        DockerHost.from_environ(environ)
    shutil.copytree(certs.client, tmp_path / ".docker")
    assert DockerHost.from_environ(environ).tls == TLSSettings(
        ca=tmp_path / ".docker" / "ca.pem",
        cert=tmp_path / ".docker" / "cert.pem",
        key=tmp_path / ".docker" / "key.pem",
        verify=True,
    )
    config = DockerHost.from_environ({**environ, "DOCKER_CONFIG": str(certs.client)})
    assert config.tls is not None
    assert config.tls.ca == certs.client / "ca.pem"
    explicit = DockerHost.from_environ(
        {**environ, "DOCKER_CONFIG": "/nonexistent", "DOCKER_CERT_PATH": str(certs.client)}
    )
    assert explicit.tls == config.tls


def test_docker_tls_alone_does_not_verify_the_server(certs: Certificates, tmp_path: Path) -> None:
    directory = tmp_path / "certs"
    shutil.copytree(certs.client, directory)
    (directory / "ca.pem").unlink()  # not read without verification
    with tls_server.serving(certs.server_other_name) as port:
        environ = _environ(port, directory, DOCKER_TLS_VERIFY="", DOCKER_TLS="1")
        host = DockerHost.from_environ(environ)
        assert host.tls is not None
        assert not host.tls.verify
        assert _ping(host)[0] == b"OK"
    with pytest.raises(TLSConfigError, match=r"ca\.pem is missing"):  # verify wins over DOCKER_TLS
        DockerHost.from_environ({**environ, "DOCKER_TLS_VERIFY": "1"})
