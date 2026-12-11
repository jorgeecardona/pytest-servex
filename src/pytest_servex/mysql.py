"""MySQL and MariaDB: the service definitions and a database per worker.

One server per run. Each worker gets its own database, created empty when the worker
starts and dropped when it ends. MySQL has no ``CREATE DATABASE ... TEMPLATE``, so there
is no template to copy: the prepare function runs once on each worker database.

The ready check reads the server's first packet over a plain socket and needs no client
library. Creating and dropping databases needs a login, and that uses PyMySQL. PyMySQL is
imported inside the functions that connect, never at module level: it is an optional
dependency (``pip install "pytest-servex[mysql]"``), and pytest imports this module in every
run (#29).
"""

from __future__ import annotations

import importlib
import re
import socket
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING
from urllib.parse import quote, unquote, urlsplit, urlunsplit

from pytest_servex.errors import ServexError
from pytest_servex.spec import Container, Endpoint, RunningContainer, SettingValue, Tmpfs

if TYPE_CHECKING:
    from pymysql.connections import Connection
    from pymysql.cursors import Cursor

USER = "root"
PASSWORD = "servex"  # noqa: S105  # a throwaway container on 127.0.0.1
PORT = 3306
DATA = "/var/lib/mysql"

# MySQL and MariaDB allow 64 characters in a database name.
_IDENTIFIER = re.compile(r"[a-z_][a-z0-9_]{0,63}")

HEADER_LENGTH = 4  # 3 bytes of payload length, 1 byte of sequence number
PROTOCOL_VERSION = 10  # the first payload byte of the handshake, in MySQL and in MariaDB


def require_pymysql() -> None:
    """Import PyMySQL, or raise a ``ServexError`` that says how to install it.

    Raises:
        ServexError: ``import pymysql`` raised ImportError.
    """
    try:
        importlib.import_module("pymysql")
    except ImportError as err:
        raise ServexError(
            f"the MySQL fixtures need PyMySQL, and it cannot be imported ({err}). "
            f'Install it: pip install "pytest-servex[mysql]"'
        ) from err


def greets(host: str, port: int, timeout: float = 1.0) -> bool:
    """True when a MySQL or MariaDB server sends its handshake packet on ``host:port``.

    The server speaks first: a 4-byte header (3 bytes of length, then the sequence number
    0), then a payload that starts with the protocol version, 10. A server that refuses the
    client's address sends an error packet (first byte 255), and that gives False.
    """
    try:
        with socket.create_connection((host, port), timeout) as sock:
            sock.settimeout(timeout)
            packet = sock.recv(HEADER_LENGTH + 1)
    except OSError:
        return False
    return (
        len(packet) == HEADER_LENGTH + 1
        and packet[HEADER_LENGTH - 1] == 0  # the first packet of a connection
        and packet[HEADER_LENGTH] == PROTOCOL_VERSION
    )


def _ready(started: RunningContainer) -> bool:
    """True once the server sends its handshake packet over TCP.

    Both images create the root user with a temporary server that does not listen on TCP
    (``--skip-networking``), so a handshake on TCP comes from the real server.
    """
    endpoint = started.endpoint(PORT)
    return greets(endpoint.host, endpoint.port)


# Durability settings off: test data never needs to survive a crash. Flags only, with no
# binary name first: each image's entrypoint puts its own server in front (mysqld, mariadbd).
_NO_DURABILITY = (
    "--innodb-flush-log-at-trx-commit=0",
    "--sync-binlog=0",
    "--innodb-doublewrite=0",
    "--skip-log-bin",
)

MYSQL = Container(
    image="mysql:8.4",
    ports=(PORT,),
    ready=_ready,
    env={"MYSQL_ROOT_PASSWORD": PASSWORD},
    command=_NO_DURABILITY,
    mounts=(Tmpfs(DATA),),
)
"""MySQL with durability off, no binary log, and data on tmpfs."""

MARIADB = replace(MYSQL, image="mariadb:11.4", env={"MARIADB_ROOT_PASSWORD": PASSWORD})
"""MariaDB with the same settings. The image reads another password variable."""


def is_mariadb(image: str, env: Iterable[str] = ()) -> bool:
    """True when ``image`` is a MariaDB image.

    ``env`` is ``Config.Env`` of the image: ``NAME=value`` strings. The official MariaDB
    image sets ``MARIADB_VERSION``. With no such variable, the image name decides: the part
    after the last ``/`` has ``mariadb`` in it.
    """
    if any(item.partition("=")[0] == "MARIADB_VERSION" for item in env):
        return True
    return "mariadb" in image.rsplit("/", 1)[-1].lower()


def mysql_image(image: str, env: Iterable[str] = ()) -> Container:
    """Return the MySQL or MariaDB service with another image, for example ``mariadb:11.8``.

    A MariaDB image gets ``MARIADB_ROOT_PASSWORD`` and any other image gets
    ``MYSQL_ROOT_PASSWORD``. See ``is_mariadb`` for how the image is told apart.
    """
    return replace(MARIADB if is_mariadb(image, env) else MYSQL, image=image)


def with_settings(service: Container, settings: Mapping[str, SettingValue]) -> Container:
    """Return ``service`` with each setting added as ``--name=value`` after its own flags.

    ``True`` and ``False`` become ``ON`` and ``OFF``. The server uses the last value of a
    repeated option, so a name here replaces a default such as ``sync-binlog``. Write the
    name with ``-`` or with ``_``: the server takes both.
    """
    flags = tuple(f"--{name}={_setting_value(value)}" for name, value in settings.items())
    return replace(service, command=(*service.command, *flags))


def _setting_value(value: SettingValue) -> str:
    if isinstance(value, bool):
        return "ON" if value else "OFF"
    return str(value)


def server_url(endpoint: Endpoint) -> str:
    """Return the URL of a servex container, with the root login and no database."""
    return f"mysql://{USER}:{quote(PASSWORD)}@{endpoint.host}:{endpoint.port}"


def with_database(url: str, database: str) -> str:
    """Return ``url`` pointing at ``database`` instead, keeping credentials and query."""
    parts = urlsplit(url)
    return urlunsplit(parts._replace(path=f"/{database}"))


def check_identifier(name: str) -> str:
    """Return ``name`` if it is a safe database name, else raise ValueError.

    Names go into statements between backticks. The rule refuses a backtick, uppercase and
    punctuation, so the name a user passes is the name ``SHOW DATABASES`` shows.
    """
    if not _IDENTIFIER.fullmatch(name):
        raise ValueError(f"not a safe database name: {name!r} (use [a-z_][a-z0-9_]*, max 64)")
    return name


@dataclass(frozen=True)
class UrlFields:
    """The host, port, user, password and database of a MySQL URL, as separate values."""

    host: str
    port: int
    user: str
    password: str
    database: str


def url_fields(url: str) -> UrlFields:
    """Return the host, port, user, password and database in ``url``.

    For drivers that take separate fields and no URL (PyMySQL, mysqlclient, Django
    ``DATABASES``). User, password, host and database are percent-decoded. A missing part
    gives an empty string, and a missing port gives 3306.
    """
    parts = urlsplit(url)
    return UrlFields(
        host=unquote(parts.hostname or ""),
        port=parts.port or PORT,
        user=unquote(parts.username or ""),
        password=unquote(parts.password or ""),
        database=unquote(parts.path.lstrip("/")),
    )


def connect(url: str, *, timeout: float = 10.0) -> Connection[Cursor]:
    """Open a PyMySQL connection to ``url`` (``mysql://user:password@host:port/database``).

    Autocommit is on. A URL with no database connects to none. Close the connection, or
    use it in ``contextlib.closing``.

    Raises:
        ServexError: PyMySQL cannot be imported.
    """
    require_pymysql()
    import pymysql

    fields = url_fields(url)
    return pymysql.connect(
        host=fields.host,
        port=fields.port,
        user=fields.user,
        password=fields.password,
        database=fields.database or None,
        autocommit=True,
        connect_timeout=int(timeout),
    )


def execute(url: str, *statements: str) -> None:
    """Run ``statements`` on one connection to ``url``, then close it."""
    conn = connect(url)
    try:
        with conn.cursor() as cursor:
            for statement in statements:
                cursor.execute(statement)
    finally:
        conn.close()


@dataclass(frozen=True)
class MysqlServer:
    """A MySQL or MariaDB server for this run, as a URL with a login and no database.

    Only strings: safe to hand to forked or spawned workers.
    """

    url: str

    def database_url(self, database: str) -> str:
        """Return the URL of ``database`` on this server."""
        return with_database(self.url, database)

    @property
    def host(self) -> str:
        """The host name in ``url``, percent-decoded."""
        return url_fields(self.url).host

    @property
    def port(self) -> int:
        """The port in ``url``. 3306 when the URL has none."""
        return url_fields(self.url).port

    @property
    def user(self) -> str:
        """The user name in ``url``, percent-decoded."""
        return url_fields(self.url).user

    @property
    def password(self) -> str:
        """The password in ``url``, percent-decoded."""
        return url_fields(self.url).password


@dataclass(frozen=True)
class MysqlDatabase:
    """One database on the run's server, owned by one worker."""

    name: str
    url: str

    def sqlalchemy_url(self, driver: str = "pymysql") -> str:
        """Return ``url`` with a SQLAlchemy driver in the scheme (``mysql+pymysql://``)."""
        return re.sub(r"^(mysql|mariadb)://", rf"\1+{driver}://", self.url)

    @property
    def host(self) -> str:
        """The host name in ``url``, percent-decoded."""
        return url_fields(self.url).host

    @property
    def port(self) -> int:
        """The port in ``url``. 3306 when the URL has none."""
        return url_fields(self.url).port

    @property
    def user(self) -> str:
        """The user name in ``url``, percent-decoded."""
        return url_fields(self.url).user

    @property
    def password(self) -> str:
        """The password in ``url``, percent-decoded."""
        return url_fields(self.url).password


def create_empty(server: MysqlServer, name: str) -> MysqlDatabase:
    """Create (or recreate) an empty database ``name`` and return it.

    An existing database is dropped first. The server does not wait for its open
    connections: their next statement fails.
    """
    check_identifier(name)
    execute(server.url, f"DROP DATABASE IF EXISTS `{name}`", f"CREATE DATABASE `{name}`")
    return MysqlDatabase(name=name, url=server.database_url(name))


def drop(server: MysqlServer, name: str) -> None:
    """Drop database ``name``. Missing is fine."""
    check_identifier(name)
    execute(server.url, f"DROP DATABASE IF EXISTS `{name}`")


def worker_database_name(prefix: str, worker_id: str) -> str:
    """Return the database name for one worker (``servex_f0``, ``servex_gw1``, ``servex_main``).

    The worker id comes from the parallel plugin: ``f0`` under pytest-parallex, ``gw1`` under
    pytest-xdist. A serial run gives ``servex_main``.
    """
    safe = re.sub(r"[^a-z0-9_]", "_", worker_id.lower())
    return check_identifier(f"{prefix}_{safe}")
