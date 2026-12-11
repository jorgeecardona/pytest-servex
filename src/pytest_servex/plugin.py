"""The pytest plugin: Postgres and Valkey fixtures, one server per run, one database per worker.

Fixture graph::

    servex_postgres_server   (session, once per run: container or SERVEX_POSTGRES_URL)
      -> servex_postgres_template  (session, once per run: runs servex_postgres_prepare)
        -> servex_postgres  (session, once per worker: needs worker_id)

Under pytest-parallex the first two are built in the controller before the fork, so one
container and one template serve every worker. ``servex_postgres`` requests
``worker_id``, which is how parallex knows to build it in each worker instead.
"""

from __future__ import annotations

import os
import signal
import threading
from collections.abc import Callable, Generator, Iterator, Mapping
from dataclasses import replace
from types import FrameType
from typing import Any

import pytest

from pytest_servex import _worker_id, fixtures, postgres, valkey
from pytest_servex.errors import DockerUnavailable
from pytest_servex.lifecycle import image_env, remove_stale, running
from pytest_servex.postgres import PostgresDatabase, PostgresServer
from pytest_servex.spec import Container, SettingValue
from pytest_servex.valkey import ValkeyDatabase, ValkeyServer

ENV_URL = "SERVEX_POSTGRES_URL"
ENV_IMAGE = "SERVEX_POSTGRES_IMAGE"
ENV_ARGS = "SERVEX_POSTGRES_ARGS"
ENV_VALKEY_URL = "SERVEX_VALKEY_URL"
ENV_VALKEY_IMAGE = "SERVEX_VALKEY_IMAGE"
TEMPLATE_NAME = "servex_template"
WORKER_PREFIX = "servex"

Prepare = Callable[[str], None]

ENV_MISSING = "SERVEX_MISSING"
OPTION_MISSING = "servex_missing"
MISSING_CHOICES = ("error", "skip")
MARKER = "servex"
# Every test that reaches Docker through a built-in fixture requests one of these, directly
# or through another fixture: pytest lists the whole fixture closure in ``fixturenames``.
MARKED_FIXTURES = frozenset(
    {
        "servex_postgres_service",
        "servex_postgres_server",
        "servex_valkey_service",
        "servex_valkey_server",
    }
)


def pytest_addoption(parser: pytest.Parser) -> None:
    """Add ``--servex-missing``."""
    parser.getgroup("servex").addoption(
        "--servex-missing",
        dest=OPTION_MISSING,
        choices=MISSING_CHOICES,
        default=None,
        help="What a test does when its setup cannot reach Docker: error (default) or skip. "
        f"Also the environment variable {ENV_MISSING}.",
    )


def missing_policy(config: pytest.Config) -> str:
    """Return what a test does when its setup cannot reach Docker: ``"error"`` or ``"skip"``.

    ``--servex-missing`` wins over ``SERVEX_MISSING``. The default is ``"error"`` (#21).

    Raises:
        pytest.UsageError: ``SERVEX_MISSING`` is set to another word.
    """
    chosen: str | None = config.getoption(OPTION_MISSING, None)
    policy = chosen or os.environ.get(ENV_MISSING) or "error"
    if policy not in MISSING_CHOICES:
        raise pytest.UsageError(f"{ENV_MISSING} must be error or skip, not {policy!r}")
    return policy


@pytest.hookimpl(trylast=True)
def pytest_configure(config: pytest.Config) -> None:
    """Register a fallback ``worker_id`` fixture if no parallel plugin provides one.

    ``trylast`` runs this after pytest-parallex's own ``pytest_configure``, which is where
    parallex registers its ``worker_id``.
    """
    has_worker_id = config.pluginmanager.hasplugin("xdist") or config.pluginmanager.hasplugin(
        "parallex-worker-id"
    )
    if not has_worker_id:
        config.pluginmanager.register(_worker_id, "servex-worker-id")
    config.addinivalue_line(
        "markers", f"{MARKER}: the test uses a pytest-servex fixture (set by pytest-servex)"
    )
    missing_policy(config)  # a wrong SERVEX_MISSING stops the run here


def uses_servex(item: pytest.Item) -> bool:
    """True when the test requests a servex fixture, directly or through another fixture.

    Built-in fixtures are found by name. A ``container_fixture`` fixture has a name the user
    chose, so it is found by the module its function is defined in. That reads
    ``item._fixtureinfo``, which is not public pytest API: when it is missing, only the
    built-in fixtures count (#21).
    """
    names: tuple[str, ...] = tuple(getattr(item, "fixturenames", ()))
    if not MARKED_FIXTURES.isdisjoint(names):
        return True
    info: Any = getattr(item, "_fixtureinfo", None)
    by_name: dict[str, Any] = getattr(info, "name2fixturedefs", None) or {}
    return any(
        getattr(getattr(fixturedef, "func", None), "__module__", None) == fixtures.__name__
        for fixturedefs in by_name.values()
        for fixturedef in fixturedefs
    )


@pytest.hookimpl(tryfirst=True)
def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Add the ``servex`` marker to every test that uses a servex fixture.

    ``tryfirst`` runs this before pytest applies ``-m``, so ``-m "not servex"`` deselects
    the tests that need a container (#21).
    """
    for item in items:
        if uses_servex(item):
            item.add_marker(MARKER)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_setup(item: pytest.Item) -> Generator[None]:
    """Skip the test when its setup raises ``DockerUnavailable`` and the policy is ``skip``.

    The error is caught here and not in the fixtures. pytest-parallex builds session
    fixtures in the controller, outside any test, and a skip raised there stops the run.
    pytest raises the stored error of a session fixture again for each later test, so each
    of them is skipped too. An error in the test body is never turned into a skip (#21).
    """
    try:
        return (yield)
    except DockerUnavailable as error:
        if missing_policy(item.config) == "skip":
            pytest.skip(f"Docker is not available: {error}")
        raise


Settings = Mapping[str, SettingValue]


SIGTERM_EXIT_CODE = 128 + signal.SIGTERM  # 143, what a shell reports for a SIGTERM death


def _exit_on_sigterm(_signum: int, _frame: FrameType | None) -> None:
    """Stop the run with ``pytest.exit``, so pytest runs fixture teardown before it exits.

    The default handler comes back first: a second SIGTERM kills the process at once, as it
    did before, when a teardown hangs (#24).
    """
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    pytest.exit("SIGTERM", returncode=SIGTERM_EXIT_CODE)


def pytest_sessionstart() -> None:
    """Handle SIGTERM so a cancelled run removes its containers.

    Python's default for SIGTERM ends the process with no fixture teardown, and the
    containers stay. The handler is installed only in the main thread (Python allows no
    other) and only when SIGTERM still has the default handler: a handler of the program
    or of another plugin is never replaced (#24).
    """
    if threading.current_thread() is not threading.main_thread():
        return
    if signal.getsignal(signal.SIGTERM) is signal.SIG_DFL:
        signal.signal(signal.SIGTERM, _exit_on_sigterm)


def pytest_unconfigure() -> None:
    """Give SIGTERM its default handler back, if the handler is still this plugin's (#24)."""
    if threading.current_thread() is not threading.main_thread():
        return
    if signal.getsignal(signal.SIGTERM) is _exit_on_sigterm:
        signal.signal(signal.SIGTERM, signal.SIG_DFL)


@pytest.fixture(scope="session")
def servex_postgres_settings() -> Settings:
    """Postgres server settings to add to the container. Override it to set some.

    A mapping of setting name to value, for example ``{"max_locks_per_transaction": 256}``.
    Each entry becomes ``-c name=value``; ``True`` and ``False`` become ``on`` and ``off``.
    The default is empty (#18).
    """
    return {}


@pytest.fixture(scope="session")
def servex_postgres_service(servex_postgres_settings: Settings) -> Container:
    """The container the run's Postgres server starts from. Override it to change the server.

    The default is ``postgres.POSTGRES`` with ``SERVEX_POSTGRES_IMAGE`` and
    ``SERVEX_POSTGRES_ARGS`` applied. The tmpfs path of the data directory follows the
    image's ``PG_MAJOR``, so ``postgres:latest`` and ``pgvector/pgvector:pg18`` work (#8).
    With ``SERVEX_POSTGRES_URL`` set no container starts and this value is not used.

    To change one thing, override the fixture in ``conftest.py`` and start from the default::

        @pytest.fixture(scope="session")
        def servex_postgres_service(servex_postgres_service):
            command = (*servex_postgres_service.command, "-c", "max_locks_per_transaction=256")
            return replace(servex_postgres_service, command=command)

    Request the default by naming the fixture as an argument of the override (#18).
    """
    service = postgres.POSTGRES
    if os.environ.get(ENV_URL):
        return service
    if image := os.environ.get(ENV_IMAGE):
        service = postgres.postgres_image(image, image_env(image))
    service = postgres.with_settings(service, servex_postgres_settings)
    if args := os.environ.get(ENV_ARGS):
        service = postgres.with_server_args(service, args)
    return service


@pytest.fixture(scope="session")
def servex_postgres_server(servex_postgres_service: Container) -> Iterator[PostgresServer]:
    """The run's Postgres server.

    If ``SERVEX_POSTGRES_URL`` is set (for example in CI, with a Postgres service), that
    server is used and nothing is started. The URL must reach a database the user may
    create databases from. Otherwise a container is started from ``servex_postgres_service``
    and removed at the end of the run.

    Raises:
        ServexError: psycopg cannot be imported. Raised before a container starts (#12).
    """
    postgres.require_psycopg()
    if url := os.environ.get(ENV_URL):
        yield PostgresServer(url=url)
        return
    remove_stale()
    with running(servex_postgres_service) as started:
        yield PostgresServer(url=postgres.admin_url(started.endpoint(postgres.PORT)))


@pytest.fixture(scope="session")
def servex_postgres_prepare() -> Prepare | None:
    """Override this to fill the template database: run migrations, insert seed rows.

    Return a function that takes the template's URL. It runs once per run, before any
    worker database is cloned. Close every connection it opens: Postgres refuses to copy a
    template with open connections. The default returns None, which leaves the template
    empty.
    """
    return None


@pytest.fixture(scope="session")
def servex_postgres_template(
    servex_postgres_server: PostgresServer,
    servex_postgres_prepare: Prepare | None,
) -> str:
    """The name of the template database, built once per run."""
    template = postgres.create_empty(servex_postgres_server, TEMPLATE_NAME)
    if servex_postgres_prepare is not None:
        servex_postgres_prepare(template.url)
    return template.name


@pytest.fixture(scope="session")
def servex_postgres(
    servex_postgres_server: PostgresServer,
    servex_postgres_template: str,
    worker_id: str,
) -> Iterator[PostgresDatabase]:
    """This worker's own database, a copy of the template. Dropped when the worker ends."""
    name = postgres.worker_database_name(WORKER_PREFIX, worker_id)
    database = postgres.clone(servex_postgres_server, servex_postgres_template, name)
    try:
        yield database
    finally:
        postgres.drop(servex_postgres_server, name)


@pytest.fixture
def servex_postgres_clean(
    servex_postgres_server: PostgresServer,
    servex_postgres_template: str,
    servex_postgres: PostgresDatabase,
) -> PostgresDatabase:
    """This worker's database, reset to a fresh copy of the template before the test.

    Use it instead of ``servex_postgres`` when tests must not see each other's rows. The
    reset drops the database and clones the template again, so seed data from
    ``servex_postgres_prepare`` comes back too. It runs before every test, the first one
    included: an earlier ``servex_postgres`` test may have written to the database (#5).
    It closes every open connection to the database: create engines and pools inside the
    test, or use SQLAlchemy's ``pool_pre_ping=True``.

    One measurement (``postgres:17-alpine``, a loaded machine, 2026-11-16): 175 ms per
    reset against 369 ms for one ``TRUNCATE`` of the same 66 tables. See
    ``docs/issues/16-11-2026-reset-a-worker-database-between-tests.md``.
    """
    return postgres.clone(servex_postgres_server, servex_postgres_template, servex_postgres.name)


@pytest.fixture(scope="session")
def servex_valkey_settings() -> Settings:
    """Valkey or Redis server settings to add to the container. Override it to set some.

    A mapping of setting name to value, for example ``{"maxmemory": "64mb"}``. Each entry
    becomes ``--name value``; ``True`` and ``False`` become ``yes`` and ``no``. The default is
    empty (#18).
    """
    return {}


@pytest.fixture(scope="session")
def servex_valkey_service(servex_valkey_settings: Settings) -> Container:
    """The container the run's Valkey server starts from. Override it to change the server.

    The default is ``valkey.VALKEY`` with ``SERVEX_VALKEY_IMAGE`` applied (default image
    ``valkey/valkey:8-alpine``; a ``redis:`` image works too). With ``SERVEX_VALKEY_URL`` set
    no container starts and this value is not used. Override it the way
    ``servex_postgres_service`` is overridden (#18).
    """
    service = valkey.VALKEY
    if os.environ.get(ENV_VALKEY_URL):
        return service
    if image := os.environ.get(ENV_VALKEY_IMAGE):
        binary = "redis-server" if "redis" in image.rsplit("/", 1)[-1] else "valkey-server"
        service = replace(service, image=image, command=(binary, *service.command[1:]))
    return valkey.with_settings(service, servex_valkey_settings)


@pytest.fixture(scope="session")
def servex_valkey_server(servex_valkey_service: Container) -> Iterator[ValkeyServer]:
    """The run's Valkey server.

    If ``SERVEX_VALKEY_URL`` is set (``redis://[:password@]host:port``), that server is used
    and nothing is started. Otherwise a container is started from ``servex_valkey_service``
    and removed at the end of the run.
    """
    if url := os.environ.get(ENV_VALKEY_URL):
        yield ValkeyServer(url=url)
        return
    remove_stale()
    with running(servex_valkey_service) as started:
        yield ValkeyServer(url=valkey.url_for(started.endpoint(valkey.PORT)))


@pytest.fixture(scope="session")
def servex_valkey(servex_valkey_server: ValkeyServer, worker_id: str) -> Iterator[ValkeyDatabase]:
    """This worker's own database number, flushed at worker start and at worker end."""
    database = valkey.claim(servex_valkey_server, valkey.worker_index(worker_id))
    try:
        yield database
    finally:
        valkey.claim(servex_valkey_server, database.index)


@pytest.fixture
def servex_valkey_clean(
    servex_valkey_server: ValkeyServer, servex_valkey: ValkeyDatabase
) -> ValkeyDatabase:
    """This worker's database, flushed before the test.

    Use it instead of ``servex_valkey`` when tests must not see each other's keys. It sends one
    ``FLUSHDB`` before every test, the first one included: an earlier ``servex_valkey`` test
    may have written keys. Open connections stay open (#30).
    """
    return valkey.claim(servex_valkey_server, servex_valkey.index)
