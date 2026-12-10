"""Test certificates made with the ``openssl`` CLI, and a small HTTPS server that asks for one.

The server answers ``GET /v1.41/_ping`` like a Docker daemon started with ``--tlsverify``:
it refuses a client that shows no certificate signed by its authority.
"""

from __future__ import annotations

import contextlib
import http.server
import shutil
import ssl
import subprocess
import threading
from collections.abc import Generator
from dataclasses import dataclass
from pathlib import Path

OPENSSL = shutil.which("openssl")

_AUTHORITY_CONFIG = """
[req]
distinguished_name = dn
prompt = no
x509_extensions = ext
[dn]
CN = {name}
[ext]
basicConstraints = critical,CA:TRUE
keyUsage = critical,keyCertSign,digitalSignature
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid
"""

_LEAF_EXTENSIONS = """
basicConstraints = critical,CA:FALSE
subjectKeyIdentifier = hash
authorityKeyIdentifier = keyid
"""

_KEY_ARGS = ("-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1", "-nodes")


@dataclass(frozen=True)
class Authority:
    """A certificate authority: ``ca.pem`` and ``ca-key.pem`` in ``directory``."""

    directory: Path

    @property
    def certificate(self) -> Path:
        return self.directory / "ca.pem"


def _openssl(*args: str, cwd: Path) -> None:
    if OPENSSL is None:  # the test modules skip before this
        raise RuntimeError("openssl is not installed")
    subprocess.run([OPENSSL, *args], cwd=cwd, check=True, capture_output=True)  # noqa: S603


def make_authority(directory: Path, name: str) -> Authority:
    """Create a self-signed authority in ``directory``."""
    directory.mkdir(parents=True)
    (directory / "ca.cnf").write_text(_AUTHORITY_CONFIG.format(name=name))
    _openssl(
        "req",
        "-x509",
        *_KEY_ARGS,
        "-keyout",
        "ca-key.pem",
        "-out",
        "ca.pem",
        "-days",
        "2",
        "-config",
        "ca.cnf",
        cwd=directory,
    )
    return Authority(directory)


def issue(authority: Authority, directory: Path, name: str, alt_names: str = "") -> Path:
    """Write ``ca.pem``, ``cert.pem`` and ``key.pem`` to ``directory``, as Docker names them.

    ``alt_names`` is an OpenSSL ``subjectAltName`` value such as ``DNS:localhost,IP:127.0.0.1``.
    Empty means a client certificate, which needs no names.
    """
    directory.mkdir(parents=True)
    extensions = _LEAF_EXTENSIONS + (f"subjectAltName = {alt_names}\n" if alt_names else "")
    (directory / "ext.cnf").write_text(extensions)
    _openssl(
        "req", "-new", *_KEY_ARGS, "-keyout", "key.pem", "-out", "csr.pem", "-subj", f"/CN={name}",
        cwd=directory,
    )  # fmt: skip
    _openssl(
        "x509",
        "-req",
        "-in",
        "csr.pem",
        "-CA",
        str(authority.certificate),
        "-CAkey",
        str(authority.directory / "ca-key.pem"),
        "-CAcreateserial",
        "-out",
        "cert.pem",
        "-days",
        "2",
        "-extfile",
        "ext.cnf",
        cwd=directory,
    )
    shutil.copy(authority.certificate, directory / "ca.pem")
    return directory


class _DockerLike(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def do_GET(self) -> None:  # the name http.server calls
        found = self.path == "/v1.41/_ping"
        body = b"OK" if found else b'{"message": "page not found"}'
        self.send_response(200 if found else 404)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002  # the base name
        """Print nothing: pytest output stays clean."""


@contextlib.contextmanager
def serving(files: Path | None) -> Generator[int]:
    """Serve on 127.0.0.1 and yield the port. ``files`` None means plain HTTP.

    With ``files`` (a directory from ``issue``) the server speaks TLS and requires a client
    certificate signed by the authority in its ``ca.pem``.
    """
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _DockerLike)
    if files is not None:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(files / "cert.pem", files / "key.pem")
        context.load_verify_locations(files / "ca.pem")
        context.verify_mode = ssl.CERT_REQUIRED
        server.socket = context.wrap_socket(server.socket, server_side=True)
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.05})
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
