"""A minimal Docker Engine API client: ``http.client`` over the Docker socket, stdlib only.

One ``Engine`` holds one keep-alive connection, so the create, start, and inspect requests
of a container start share it. No engine outlives a ``with`` block: under pytest-parallex a
connection inherited by forked workers breaks when they use it at once.

A ``tcp://`` host is plain HTTP unless ``DOCKER_TLS_VERIFY`` or ``DOCKER_TLS`` is set, as
with the Docker CLI. The port never decides: ``tcp://host:2376`` with neither variable is
plain HTTP (#4).
"""

from __future__ import annotations

import contextlib
import http.client
import json
import os
import socket
import ssl
import struct
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from types import TracebackType
from typing import Any, Literal, Self
from urllib.parse import urlencode, urlsplit

from pytest_servex.errors import DockerError, DockerUnavailable, TLSConfigError, docker_error

API = "/v1.41"  # Docker 20.10+, and Podman's Docker-compatible API
DEFAULT_SOCKET = "/var/run/docker.sock"


@dataclass(frozen=True)
class TLSSettings:
    """The files and the mode of a TLS connection to the Docker API.

    ``cert`` and ``key`` are the client certificate and its private key: the daemon
    checks them. ``ca`` is the certificate authority that signed the daemon's certificate.
    With ``verify`` true the daemon's certificate must chain to ``ca`` and must name the
    host of ``DOCKER_HOST``. With ``verify`` false nothing about the daemon is checked and
    ``ca`` is not read.
    """

    ca: Path
    cert: Path
    key: Path
    verify: bool

    @classmethod
    def from_environ(cls, environ: Mapping[str, str]) -> TLSSettings | None:
        """Read the Docker TLS variables. Return None when they do not ask for TLS.

        The rules are the Docker CLI's (#4):

        - ``DOCKER_TLS_VERIFY`` set to any non-empty value, ``0`` and ``false`` included:
          TLS, and the daemon's certificate is verified.
        - ``DOCKER_TLS`` non-empty and ``DOCKER_TLS_VERIFY`` empty: TLS, and the daemon's
          certificate is not verified.
        - Neither: no TLS. ``DOCKER_CERT_PATH`` alone does not turn TLS on.

        The files are ``ca.pem``, ``cert.pem`` and ``key.pem`` in ``DOCKER_CERT_PATH``, then
        ``DOCKER_CONFIG``, then ``~/.docker``.

        Raises:
            TLSConfigError: A file that the mode needs is missing. There is no fallback
                to plain HTTP: a request can create a privileged container.
        """
        verify = bool(environ.get("DOCKER_TLS_VERIFY"))
        if not verify and not environ.get("DOCKER_TLS"):
            return None
        asked_by = "DOCKER_TLS_VERIFY" if verify else "DOCKER_TLS"
        for source in ("DOCKER_CERT_PATH", "DOCKER_CONFIG"):
            if environ.get(source):
                directory = Path(environ[source])
                break
        else:
            source, directory = "the default of DOCKER_CERT_PATH", Path.home() / ".docker"
        settings = cls(
            ca=directory / "ca.pem",
            cert=directory / "cert.pem",
            key=directory / "key.pem",
            verify=verify,
        )
        for path in settings.files():
            if not path.is_file():
                raise TLSConfigError(
                    f"{asked_by} is set, so the Docker API needs TLS, but {path} is missing "
                    f"(directory from {source}). Set DOCKER_CERT_PATH to the directory "
                    f"with ca.pem, cert.pem and key.pem."
                )
        return settings

    def files(self) -> tuple[Path, ...]:
        """Return the files this mode reads: ``ca`` only with ``verify``, then ``cert``, ``key``."""
        return (self.ca, self.cert, self.key) if self.verify else (self.cert, self.key)

    def context(self) -> ssl.SSLContext:
        """Build the client context: TLS 1.2 or newer, with the client certificate loaded.

        With ``verify`` the context checks the certificate chain against ``ca`` only (not
        the system store) and checks the host name against the certificate's names.

        Raises:
            TLSConfigError: A file cannot be read, or is not a PEM certificate or key.
        """
        try:
            if self.verify:
                context = ssl.create_default_context(cafile=str(self.ca))
            else:
                context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
                context.minimum_version = ssl.TLSVersion.TLSv1_2
                context.check_hostname = False
                context.verify_mode = ssl.CERT_NONE
            # An empty password makes an encrypted key fail here. Without it OpenSSL
            # prompts on the terminal, and a test run waits for input.
            context.load_cert_chain(certfile=str(self.cert), keyfile=str(self.key), password="")
        except (OSError, ValueError) as err:  # ssl.SSLError is an OSError
            names = ", ".join(str(path) for path in self.files())
            raise TLSConfigError(f"cannot load the Docker TLS files ({names}): {err}") from err
        return context


@dataclass(frozen=True)
class DockerHost:
    """Where the Docker API listens, and where published ports are reachable.

    ``kind`` is ``"unix"`` (``address`` is a socket path) or ``"tcp"`` (``address`` is a
    host name). ``published_host`` is the address tests connect to. ``tls`` is None for
    plain HTTP, and always None for a unix socket.
    """

    kind: Literal["unix", "tcp"]
    address: str
    port: int
    published_host: str
    tls: TLSSettings | None = None

    @classmethod
    def from_env(
        cls,
        docker_host: str | None,
        published_host: str | None = None,
        tls: TLSSettings | None = None,
    ) -> DockerHost:
        """Parse a ``DOCKER_HOST`` value. Unset means the local default socket.

        ``published_host`` (from ``SERVEX_HOST``) overrides where tests connect. Set it when
        the published ports are on another address than the API. With a ``tcp://`` host the
        default is the host name of ``DOCKER_HOST``, so a GitLab ``docker:dind`` service
        needs no ``SERVEX_HOST``: the API and the ports are both on ``docker``.
        The host is never guessed from "am I inside a container" checks: they break.

        ``tls`` is kept for a ``tcp://`` host and dropped for a unix socket, as docker-py
        does. The port does not turn TLS on.

        Raises:
            ValueError: An ``ssh://`` or other unsupported scheme.
        """
        if not docker_host:
            return cls("unix", DEFAULT_SOCKET, 0, published_host or "127.0.0.1")
        parts = urlsplit(docker_host)
        if parts.scheme == "unix":
            return cls("unix", parts.path, 0, published_host or "127.0.0.1")
        if parts.scheme in {"tcp", "http"} and parts.hostname:
            return cls(
                "tcp", parts.hostname, parts.port or 2375, published_host or parts.hostname, tls
            )
        raise ValueError(f"unsupported DOCKER_HOST {docker_host!r}: use unix:// or tcp://")

    @classmethod
    def from_environ(cls, environ: Mapping[str, str]) -> DockerHost:
        """Read ``DOCKER_HOST``, ``SERVEX_HOST`` and the Docker TLS variables.

        The TLS variables are read only for a ``tcp://`` host. With a unix socket they
        are ignored, and missing certificate files are not an error.

        Raises:
            ValueError: An unsupported ``DOCKER_HOST`` scheme.
            TLSConfigError: TLS is asked for and a certificate file is missing.
        """
        host = cls.from_env(environ.get("DOCKER_HOST"), environ.get("SERVEX_HOST"))
        if host.kind == "unix":
            return host
        return replace(host, tls=TLSSettings.from_environ(environ))

    def where(self) -> str:
        """Return the API address for an error message."""
        return self.address if self.kind == "unix" else f"{self.address}:{self.port}"


class _UnixConnection(http.client.HTTPConnection):
    def __init__(self, path: str, timeout: float) -> None:
        super().__init__("localhost", timeout=timeout)
        self._path = path

    def connect(self) -> None:
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.settimeout(self.timeout)
        sock.connect(self._path)
        self.sock = sock


class Engine:
    """One connection to the Docker API. Use it as a context manager."""

    def __init__(self, host: DockerHost | None = None, timeout: float = 120.0) -> None:
        """Open nothing yet; the first request connects.

        Raises:
            TLSConfigError: The environment asks for TLS and a certificate file is
                missing or unreadable.
        """
        self.host = host or DockerHost.from_environ(os.environ)
        if self.host.kind == "unix":
            self._conn: http.client.HTTPConnection = _UnixConnection(self.host.address, timeout)
        elif self.host.tls is None:
            self._conn = http.client.HTTPConnection(
                self.host.address, self.host.port, timeout=timeout
            )
        else:
            self._conn = http.client.HTTPSConnection(
                self.host.address, self.host.port, timeout=timeout, context=self.host.tls.context()
            )

    @property
    def tls_version(self) -> str | None:
        """The TLS version of the open connection, for example ``TLSv1.3``.

        None when the connection is plain HTTP or a unix socket, or is not open.
        """
        sock = self._conn.sock  # None before the first request; the stub says socket
        return sock.version() if isinstance(sock, ssl.SSLSocket) else None

    def __enter__(self) -> Self:
        """Return the engine."""
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        """Close the connection."""
        self._conn.close()

    def _send(
        self, method: str, path: str, query: Mapping[str, str] | None, body: object
    ) -> http.client.HTTPResponse:
        url = API + path + (f"?{urlencode(query)}" if query else "")
        payload = None if body is None else json.dumps(body).encode()
        headers = {"Content-Type": "application/json"} if payload is not None else {}
        where = self.host.where()
        try:
            self._conn.request(method, url, body=payload, headers=headers)
            return self._conn.getresponse()
        except (FileNotFoundError, ConnectionRefusedError) as err:
            raise DockerUnavailable(f"cannot reach the Docker API at {where}: {err}") from err
        except ssl.SSLError as err:
            # With TLS 1.3 a daemon that refuses the client certificate answers only here,
            # on the first read after the handshake.
            raise DockerUnavailable(f"TLS to the Docker API at {where} failed: {err}") from err

    def call(
        self,
        method: str,
        path: str,
        *,
        query: Mapping[str, str] | None = None,
        body: object = None,
    ) -> Any:  # noqa: ANN401  # JSON of many shapes
        """Send one request and return the decoded JSON body (None when empty).

        Raises:
            DockerError: The status is 400 or above.
        """
        response = self._send(method, path, query, body)
        data = response.read()
        if response.status >= 400:  # noqa: PLR2004
            message = data.decode(errors="replace")
            with contextlib.suppress(ValueError):
                message = json.loads(data).get("message", message)
            raise docker_error(response.status, message)
        return json.loads(data) if data else None

    def stream_json(self, method: str, path: str, *, query: Mapping[str, str]) -> Iterator[Any]:
        """Send one request and yield each JSON line of a streamed body, as it arrives.

        Used for image pulls, so progress is never held in memory as a whole.

        Raises:
            DockerError: The status is 400 or above, or a streamed line carries ``error``.
        """
        response = self._send(method, path, query, None)
        if response.status >= 400:  # noqa: PLR2004
            raise docker_error(response.status, response.read().decode(errors="replace"))
        for line in response:
            if line.strip():
                item = json.loads(line)
                if "error" in item:
                    raise DockerError(500, str(item["error"]))
                yield item

    def raw(self, method: str, path: str, *, query: Mapping[str, str]) -> bytes:
        """Send one request and return the raw body. Raises ``DockerError`` on 400 or above."""
        response = self._send(method, path, query, None)
        data = response.read()
        if response.status >= 400:  # noqa: PLR2004
            raise docker_error(response.status, data.decode(errors="replace"))
        return data


def demux_logs(data: bytes) -> str:
    """Return the text of a non-TTY log stream, dropping Docker's 8-byte frame headers.

    Each frame is: stream type (1 byte), 3 zero bytes, payload length (4 bytes, big
    endian), payload. Data that does not start with a valid header is returned as is.
    """
    out: list[bytes] = []
    offset = 0
    while offset + 8 <= len(data):
        kind, length = struct.unpack(">B3xI", data[offset : offset + 8])
        if kind not in {0, 1, 2}:
            return data.decode(errors="replace")
        out.append(data[offset + 8 : offset + 8 + length])
        offset += 8 + length
    return b"".join(out).decode(errors="replace")
