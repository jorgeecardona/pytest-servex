"""Postgres: the service definition, a migrated template database, and a clone per worker.

The template is built once per run (migrations and seed data go in here). Each worker
then gets its own database with ``CREATE DATABASE ... TEMPLATE``, which copies the
template's files instead of replaying migrations.

psycopg is imported inside the functions that connect, never at module level. pytest
imports this module in every run, and ``import psycopg`` raises ImportError on a machine
with no libpq. That must not break a run that uses no Postgres (#12).
"""

from __future__ import annotations

import hashlib
import importlib
import re
import shlex
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal
from urllib.parse import quote, unquote, urlsplit, urlunsplit

from pytest_servex.errors import ServexError
from pytest_servex.spec import Container, Endpoint, RunningContainer, SettingValue, Tmpfs

if TYPE_CHECKING:
    import psycopg

USER = "servex"
PASSWORD = "servex"  # noqa: S105  # a throwaway container on 127.0.0.1
ADMIN_DATABASE = "postgres"

_IDENTIFIER = re.compile(r"[a-z_][a-z0-9_]{0,62}")
_NAME_PART = re.compile(r"[a-z0-9_]+")
_PG_IN_TAG = re.compile(r"pg(\d+)")
_LEADING_NUMBER = re.compile(r"(\d+)")


PORT = 5432
FIRST_MAJOR_WITH_NEW_DATA_PATH = 18
FIRST_VERSION_NUM_WITH_STRATEGY = 150000

CloneStrategy = Literal["FILE_COPY", "WAL_LOG"]

TEMPLATE_COMPLETE = "pytest-servex: template complete"
"""The comment on a keyed template database whose prepare function ended with no error (#26)."""

KEY_MAX_LENGTH = 32
_KEY = re.compile(rf"[a-z0-9_]{{1,{KEY_MAX_LENGTH}}}")
HASH_LENGTH = 16


def require_psycopg() -> None:
    """Import psycopg, or raise a ``ServexError`` that says how to install it.

    psycopg installs without a libpq, and then its import fails. ``psycopg[binary]``
    brings a libpq (#12).

    Raises:
        ServexError: ``import psycopg`` raised ImportError.
    """
    try:
        importlib.import_module("psycopg")
    except ImportError as err:
        raise ServexError(
            f"the Postgres fixtures need psycopg, and it cannot be imported ({err}). "
            f'Install it with a libpq: pip install "psycopg[binary]"'
        ) from err


def _ready(started: RunningContainer) -> bool:
    """True once Postgres answers a query over TCP.

    The image runs ``initdb`` with a temporary server that does not listen on TCP, so a
    TCP connection only succeeds once the real server is up.
    """
    require_psycopg()
    import psycopg

    try:
        with psycopg.connect(admin_url(started.endpoint(PORT)), connect_timeout=1) as conn:
            conn.execute("SELECT 1")
    except psycopg.OperationalError:
        return False
    return True


POSTGRES = Container(
    image="postgres:17-alpine",
    ports=(PORT,),
    ready=_ready,
    env={"POSTGRES_USER": USER, "POSTGRES_PASSWORD": PASSWORD},
    # Durability settings off: test data never needs to survive a crash.
    command=(
        "postgres",
        "-c",
        "fsync=off",
        "-c",
        "synchronous_commit=off",
        "-c",
        "full_page_writes=off",
    ),
    mounts=(Tmpfs("/var/lib/postgresql/data"),),
)
"""Postgres with durability off and data on tmpfs.

Docker empties tmpfs when the container stops, so a restart starts a new empty database. Use
``replace(POSTGRES, mounts=())`` to keep data across a restart (#3).
"""


def admin_url(endpoint: Endpoint) -> str:
    """Return the libpq URL of the ``postgres`` database on a servex container."""
    return f"postgresql://{USER}:{quote(PASSWORD)}@{endpoint.host}:{endpoint.port}/{ADMIN_DATABASE}"


def with_database(url: str, database: str) -> str:
    """Return ``url`` pointing at ``database`` instead, keeping credentials and query."""
    parts = urlsplit(url)
    return urlunsplit(parts._replace(path=f"/{database}"))


def check_identifier(name: str) -> str:
    """Return ``name`` if it is a safe unquoted Postgres identifier, else raise ValueError.

    Names are quoted with ``psycopg.sql.Identifier``. The rule still refuses uppercase and
    punctuation, so the name a user passes is the name ``psql`` shows, with no quoting.
    """
    if not _IDENTIFIER.fullmatch(name):
        raise ValueError(f"not a safe database name: {name!r} (use [a-z_][a-z0-9_]*, max 63)")
    return name


@dataclass(frozen=True)
class UrlFields:
    """The host, port, user and password of a Postgres URL, as separate values."""

    host: str
    port: int
    user: str
    password: str


def url_fields(url: str) -> UrlFields:
    """Return the host, port, user and password in ``url``.

    For settings that take separate fields and no URL (Django ``DATABASES``, keyword
    arguments of asyncpg). User, password and host are percent-decoded: ``p%40ss`` gives
    ``p@ss``. A missing part gives an empty string, and a missing port gives 5432. Only the
    part before the path is read: ``?host=`` and ``?port=`` in the query are not (#23).
    """
    parts = urlsplit(url)
    return UrlFields(
        host=unquote(parts.hostname or ""),
        port=parts.port or PORT,
        user=unquote(parts.username or ""),
        password=unquote(parts.password or ""),
    )


@dataclass(frozen=True)
class PostgresServer:
    """A Postgres server for this run, as a URL to its admin (``postgres``) database.

    Only strings: safe to hand to forked or spawned workers.
    """

    url: str

    def database_url(self, database: str) -> str:
        """Return the URL of ``database`` on this server."""
        return with_database(self.url, database)

    @property
    def host(self) -> str:
        """The host name in ``url``, percent-decoded. Empty when the URL has none (#23)."""
        return url_fields(self.url).host

    @property
    def port(self) -> int:
        """The port in ``url``. 5432 when the URL has none (#23)."""
        return url_fields(self.url).port

    @property
    def user(self) -> str:
        """The user name in ``url``, percent-decoded. Empty when the URL has none (#23)."""
        return url_fields(self.url).user

    @property
    def password(self) -> str:
        """The password in ``url``, percent-decoded. Empty when the URL has none (#23)."""
        return url_fields(self.url).password


@dataclass(frozen=True)
class PostgresDatabase:
    """One database on the run's server, owned by one worker."""

    name: str
    url: str

    def sqlalchemy_url(self, driver: str = "psycopg") -> str:
        """Return ``url`` with a SQLAlchemy driver in the scheme (``postgresql+psycopg://``)."""
        return re.sub(r"^postgres(ql)?://", f"postgresql+{driver}://", self.url)

    @property
    def host(self) -> str:
        """The host name in ``url``, percent-decoded. Empty when the URL has none (#23)."""
        return url_fields(self.url).host

    @property
    def port(self) -> int:
        """The port in ``url``. 5432 when the URL has none (#23)."""
        return url_fields(self.url).port

    @property
    def user(self) -> str:
        """The user name in ``url``, percent-decoded. Empty when the URL has none (#23)."""
        return url_fields(self.url).user

    @property
    def password(self) -> str:
        """The password in ``url``, percent-decoded. Empty when the URL has none (#23)."""
        return url_fields(self.url).password


def _terminate_and_drop(conn: psycopg.Connection[Any], name: str) -> None:
    from psycopg import sql

    # WITH (FORCE) closes other sessions on the database first (Postgres 13+).
    conn.execute(sql.SQL("DROP DATABASE IF EXISTS {} WITH (FORCE)").format(sql.Identifier(name)))


def create_empty(server: PostgresServer, name: str) -> PostgresDatabase:
    """Create (or recreate) an empty database ``name`` and return it."""
    check_identifier(name)
    require_psycopg()
    import psycopg
    from psycopg import sql

    with psycopg.connect(server.url, autocommit=True) as conn:
        _terminate_and_drop(conn, name)
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
    return PostgresDatabase(name=name, url=server.database_url(name))


def clone_strategy(
    server_version_num: int, strategy: CloneStrategy | None = None
) -> CloneStrategy | None:
    """Return the ``STRATEGY`` to clone with on this server, or None for no ``STRATEGY`` clause.

    ``server_version_num`` is the server's own setting: 170012 for Postgres 17.12. Postgres 15
    added the clause and made ``WAL_LOG`` its default. ``FILE_COPY`` copies the template's files
    and was the only way before 15. With ``strategy`` None, a server of 15 or newer gets
    ``FILE_COPY``. A server older than 15 always gets None: the keyword is a syntax error
    there (#20).
    """
    if server_version_num < FIRST_VERSION_NUM_WITH_STRATEGY:
        return None
    return strategy or "FILE_COPY"


def clone(
    server: PostgresServer,
    template: str,
    name: str,
    *,
    strategy: CloneStrategy | None = None,
) -> PostgresDatabase:
    """Create (or recreate) database ``name`` as a copy of database ``template``.

    Postgres refuses to copy a template that has open connections, so close every
    connection to the template before calling this.

    Args:
        server: The server that holds ``template``.
        template: The database to copy.
        name: The database to create. An existing one is dropped first.
        strategy: ``"FILE_COPY"`` or ``"WAL_LOG"``. None means ``FILE_COPY`` on Postgres 15 or
            newer. Not used on an older server, which has one way to copy (#20).
    """
    check_identifier(template)
    check_identifier(name)
    require_psycopg()
    import psycopg
    from psycopg import sql

    with psycopg.connect(server.url, autocommit=True) as conn:
        row = conn.execute("SHOW server_version_num").fetchone()
        chosen = clone_strategy(int(row[0]) if row else 0, strategy)
        _terminate_and_drop(conn, name)
        statement = sql.SQL("CREATE DATABASE {} TEMPLATE {}").format(
            sql.Identifier(name), sql.Identifier(template)
        )
        if chosen is not None:
            # A literal from CloneStrategy, never user text.
            statement += sql.SQL(" STRATEGY = " + chosen)
        conn.execute(statement)
    return PostgresDatabase(name=name, url=server.database_url(name))


def drop(server: PostgresServer, name: str) -> None:
    """Drop database ``name``, closing its open connections first. Missing is fine."""
    check_identifier(name)
    require_psycopg()
    import psycopg

    with psycopg.connect(server.url, autocommit=True) as conn:
        _terminate_and_drop(conn, name)


def load_sql(url: str, files: Iterable[Path]) -> None:
    """Run each SQL file on the database at ``url``, in the order given.

    Each file runs on its own connection, in one transaction: a file that fails leaves
    nothing of itself behind. A file may hold many statements. The text goes to the server
    as it is, so psql commands (lines that start with a backslash) and the data lines of
    ``COPY ... FROM stdin`` do not work: dump with ``pg_dump --inserts``. A statement that
    cannot run in a transaction (``CREATE DATABASE``, ``VACUUM``) fails too. Every
    connection is closed on return, so the database can be copied as a template (#28).

    Raises:
        ServexError: A file cannot be read, or the server refused a statement. The message
            names the file.
    """
    require_psycopg()
    import psycopg

    for path in files:
        try:
            text = path.read_bytes()
        except OSError as err:
            raise ServexError(f"cannot read the SQL file {path}: {err}") from err
        if not text.strip():
            continue  # the server has no answer for an empty query
        try:
            with psycopg.connect(url) as conn:
                conn.execute(text)
        except psycopg.Error as err:
            raise ServexError(f"the SQL file {path} failed: {err}") from err


def keyed_template_name(name: str, key: str) -> str:
    """Return the name of the template database for ``key``: ``name``, ``_`` and ``key`` (#26).

    Raises:
        ValueError: ``key`` is empty, longer than 32 characters or has a character outside
            ``[a-z0-9_]``, or the whole name is longer than 63 characters.
    """
    if not _KEY.fullmatch(key):
        raise ValueError(
            f"not a safe template key: {key!r} (use [a-z0-9_], 1 to {KEY_MAX_LENGTH} characters)"
        )
    return check_identifier(f"{name}_{key}")


def _files_under(path: Path) -> list[tuple[str, Path]]:
    """Return ``(name, file)`` for ``path``, or for each file below it when it is a folder."""
    if not path.is_dir():
        return [(path.name, path)]
    return sorted(
        (found.relative_to(path).as_posix(), found)
        for found in path.rglob("*")
        # Python writes __pycache__ when it imports a migration. It is not a migration.
        if found.is_file() and "__pycache__" not in found.relative_to(path).parts
    )


def hash_files(paths: Iterable[Path]) -> str:
    """Return a template key made from the content of ``paths``: 16 hex characters.

    Use it as the value of ``servex_postgres_template_key``, with the files that decide what
    is in the template (the migrations folder, ``schema.sql``). The key changes when a file
    changes, is added, is removed or is renamed.

    - A folder counts every file below it, by its path inside the folder. ``__pycache__``
      folders are skipped.
    - A file counts by its file name and its content. The folder it is in does not count,
      so two checkouts of one repo give the same key.
    - The order of ``paths`` counts.

    Raises:
        ServexError: A path does not exist or cannot be read (#26).
    """
    digest = hashlib.sha256()
    for path in paths:
        try:
            if not path.exists():
                raise FileNotFoundError(f"{path} does not exist")
            for name, file in _files_under(path):
                content = file.read_bytes()
                # Lengths first, so two files never hash like one file with both contents.
                digest.update(f"{len(name.encode())} {len(content)} ".encode())
                digest.update(name.encode())
                digest.update(content)
        except OSError as err:
            raise ServexError(f"cannot hash {path} for the template key: {err}") from err
    return digest.hexdigest()[:HASH_LENGTH]


def _lock_number(name: str) -> int:
    """Return the advisory lock number for a template name: a signed 64-bit integer."""
    return int.from_bytes(hashlib.sha256(name.encode()).digest()[:8], "big", signed=True)


def template_is_complete(server: PostgresServer, name: str) -> bool:
    """True when database ``name`` exists and carries the ``TEMPLATE_COMPLETE`` comment (#26)."""
    check_identifier(name)
    require_psycopg()
    import psycopg

    with psycopg.connect(server.url, autocommit=True) as conn:
        return _is_complete(conn, name)


def _is_complete(conn: psycopg.Connection[Any], name: str) -> bool:
    row = conn.execute(
        "SELECT shobj_description(oid, 'pg_database') FROM pg_database WHERE datname = %s",
        (name,),
    ).fetchone()
    return row is not None and row[0] == TEMPLATE_COMPLETE


def ensure_template(
    server: PostgresServer, name: str, prepare: Callable[[str], None] | None
) -> bool:
    """Build the template database ``name`` unless a complete one exists. True when built.

    A complete template is one with the ``TEMPLATE_COMPLETE`` comment. The comment is set
    after ``prepare`` returns, so a ``prepare`` that raised, or a run that was killed, leaves
    a database with no comment. That one is dropped and built again here.

    The check and the build run under a Postgres advisory lock on the template name. Two
    pytest sessions that start at the same time on one server build the template once: the
    second waits, then finds it complete. The lock ends with its connection, so a killed
    session does not keep it (#26).

    Args:
        server: The server to build on.
        name: The database name, for example from ``keyed_template_name``.
        prepare: Called with the template's URL after the database is created. None leaves
            it empty.
    """
    check_identifier(name)
    require_psycopg()
    import psycopg
    from psycopg import sql

    with psycopg.connect(server.url, autocommit=True) as conn:
        conn.execute("SELECT pg_advisory_lock(%s)", (_lock_number(name),))
        if _is_complete(conn, name):
            return False
        _terminate_and_drop(conn, name)
        conn.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(name)))
        if prepare is not None:
            prepare(server.database_url(name))
        conn.execute(
            sql.SQL("COMMENT ON DATABASE {} IS {}").format(
                sql.Identifier(name), sql.Literal(TEMPLATE_COMPLETE)
            )
        )
    return True


def worker_database_name(prefix: str, worker_id: str) -> str:
    """Return the database name for one worker (``servex_f0``, ``servex_gw1``, ``servex_main``).

    The worker id comes from the parallel plugin: ``f0`` under pytest-parallex, ``gw1`` under
    pytest-xdist. A serial run gives ``servex_main``. With pytest-xdist installed and no
    ``-n``, the id is xdist's ``master``, so the name is ``servex_master``.
    """
    safe = re.sub(r"[^a-z0-9_]", "_", worker_id.lower())
    return check_identifier(f"{prefix}_{safe}")


def named_database_name(prefix: str, worker_id: str, name: str) -> str:
    """Return the name of one more database of a worker (``servex_f0_analytics``).

    It is the worker's database name, ``_`` and ``name`` (#22).

    Raises:
        ValueError: ``name`` is empty or has a character outside ``[a-z0-9_]``, or the whole
            name is longer than 63 characters.
    """
    if not _NAME_PART.fullmatch(name):
        raise ValueError(f"not a safe database name part: {name!r} (use [a-z0-9_]+)")
    return check_identifier(f"{worker_database_name(prefix, worker_id)}_{name}")


def major_from_env(env: Iterable[str]) -> int | None:
    """Return the Postgres major version in an image's environment (``PG_MAJOR=18``).

    ``env`` is ``Config.Env`` of the image: ``NAME=value`` strings. Returns None when
    ``PG_MAJOR`` is missing or is not a number.
    """
    for item in env:
        name, _, value = item.partition("=")
        if name == "PG_MAJOR" and value.isdigit():
            return int(value)
    return None


def major_from_tag(image: str) -> int | None:
    """Return the Postgres major version that the image's tag names, or None.

    ``pg18`` anywhere in the tag wins (``pgvector/pgvector:0.8.1-pg18``), then a number at
    the start (``postgres:18.1-alpine``). No tag, ``latest`` and a digest give None.
    """
    name = image.split("@", 1)[0]
    _, sep, tag = name.rpartition(":")
    if not sep or "/" in tag:  # no tag; the colon belongs to a registry port
        return None
    found = _PG_IN_TAG.search(tag) or _LEADING_NUMBER.match(tag)
    return int(found.group(1)) if found else None


def with_server_args(service: Container, args: str) -> Container:
    """Return ``service`` with the server flags in ``args`` added after its own.

    ``args`` is split like a shell line, so ``-c max_locks_per_transaction=256`` works. Postgres
    uses the last value of a setting, so a flag here replaces a default of ``POSTGRES`` such as
    ``fsync=off``. An empty or blank ``args`` changes nothing (#17).

    Raises:
        ServexError: ``args`` has an unclosed quote.
    """
    try:
        extra = tuple(shlex.split(args))
    except ValueError as error:
        raise ServexError(f"SERVEX_POSTGRES_ARGS is not valid: {error}") from error
    return replace(service, command=(*service.command, *extra))


def with_settings(service: Container, settings: Mapping[str, SettingValue]) -> Container:
    """Return ``service`` with each setting added as ``-c name=value`` after its own flags.

    ``True`` and ``False`` become ``on`` and ``off``. Postgres uses the last value of a setting,
    so a name here replaces a default of ``POSTGRES`` such as ``fsync`` (#18).
    """
    flags = tuple(
        flag
        for name, value in settings.items()
        for flag in ("-c", f"{name}={_setting_value(value)}")
    )
    return replace(service, command=(*service.command, *flags))


def _setting_value(value: SettingValue) -> str:
    if isinstance(value, bool):
        return "on" if value else "off"
    return str(value)


def postgres_image(image: str, env: Iterable[str] = ()) -> Container:
    """Return the Postgres service with another image, for example ``postgres:18``.

    Postgres 18 images keep data under ``/var/lib/postgresql`` instead of
    ``/var/lib/postgresql/data``, so the tmpfs mount follows the major version.

    The major version is read from ``env``, the image's own environment (``PG_MAJOR``),
    and from the tag only when ``env`` does not have it. So ``postgres:latest`` needs
    ``env``. With no version in either place the mount is ``/var/lib/postgresql/data`` (#8).
    """
    major = major_from_env(env) or major_from_tag(image)
    new_layout = major is not None and major >= FIRST_MAJOR_WITH_NEW_DATA_PATH
    data = "/var/lib/postgresql" if new_layout else "/var/lib/postgresql/data"
    return replace(POSTGRES, image=image, mounts=(Tmpfs(data),))
