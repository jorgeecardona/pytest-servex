"""The pytest plugin: fixtures for Postgres, MySQL and Valkey, with one database per worker.

Fixture graph::

    servex_postgres_server   (session, once per run: container or SERVEX_POSTGRES_URL)
      -> servex_postgres_template  (session, once per run: runs servex_postgres_prepare,
                                    or finds the template of servex_postgres_template_key)
        -> servex_postgres  (session, once per worker: needs worker_id)
        -> servex_postgres_factory  (session, once per worker: more databases by name)

Under pytest-parallex the first two are built in the controller before the fork, so one
container and one template serve every worker. ``servex_postgres`` requests
``worker_id``, which is how parallex knows to build it in each worker instead.

MySQL and MariaDB have no template::

    servex_mysql_server   (session, once per run: container or SERVEX_MYSQL_URL)
      -> servex_mysql  (session, once per worker: creates the database, runs servex_mysql_prepare)

Under pytest-xdist each worker runs its own session. The controller sends a ``SharedRun``
to every worker (``pytest_configure_node``). The first worker that needs the server starts
the container under a file lock, and the first that needs the template builds it. The
others read the URL and the name from a file. The controller removes the container in
``pytest_sessionfinish`` (#19).
"""

from __future__ import annotations

import os
import shutil
import signal
import tempfile
import threading
import warnings
from collections.abc import Callable, Generator, Iterator, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from types import FrameType
from typing import Any, Protocol

import pytest

from pytest_servex import _worker_id, fixtures, mysql, postgres, valkey
from pytest_servex._shared import WORKERINPUT_KEY, SharedRun, lock_timeout_from_env, once
from pytest_servex.errors import DockerUnavailable, ServexError
from pytest_servex.lifecycle import (
    image_env,
    max_age_from_env,
    remove_run,
    remove_stale,
    running,
    start_shared,
)
from pytest_servex.mysql import MysqlDatabase, MysqlServer
from pytest_servex.postgres import PostgresDatabase, PostgresServer
from pytest_servex.spec import Container, SettingValue
from pytest_servex.valkey import ValkeyDatabase, ValkeyServer

ENV_URL = "SERVEX_POSTGRES_URL"
ENV_IMAGE = "SERVEX_POSTGRES_IMAGE"
ENV_ARGS = "SERVEX_POSTGRES_ARGS"
ENV_VALKEY_URL = "SERVEX_VALKEY_URL"
ENV_VALKEY_IMAGE = "SERVEX_VALKEY_IMAGE"
ENV_MYSQL_URL = "SERVEX_MYSQL_URL"
ENV_MYSQL_IMAGE = "SERVEX_MYSQL_IMAGE"
# MySQL 8.4 needed 8 s to start on a laptop (2026-12-11), and a small CI runner is slower.
# The default of ``start`` is 60 s.
MYSQL_START_TIMEOUT = 180.0
TEMPLATE_NAME = "servex_template"
WORKER_PREFIX = "servex"

Prepare = Callable[[str], None]


class MakeDatabase(Protocol):
    """The function ``servex_postgres_factory`` returns."""

    def __call__(self, name: str, template: str | None = None) -> PostgresDatabase:
        """Return this worker's database ``name``, a copy of ``template``.

        Args:
            name: The last part of the database name: ``analytics`` gives
                ``servex_<worker>_analytics``.
            template: The database to copy. None means the run's template.

        Raises:
            ValueError: ``name`` is empty or has a character outside ``[a-z0-9_]``, or the
                database name is longer than 63 characters.
            ServexError: ``name`` was made before from another template (#22).
        """
        ...


@dataclass(frozen=True)
class _Made:
    """A database ``servex_postgres_factory`` made, and the template it is a copy of."""

    template: str
    database: PostgresDatabase


ENV_MISSING = "SERVEX_MISSING"
OPTION_MISSING = "servex_missing"
INI_LOAD = "servex_postgres_load"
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
        "servex_mysql_service",
        "servex_mysql_server",
    }
)


def pytest_addoption(parser: pytest.Parser) -> None:
    """Add ``--servex-missing`` and the ini option ``servex_postgres_load``."""
    parser.addini(
        INI_LOAD,
        type="args",
        default=[],
        help="SQL files to run on the Postgres template database, in order. "
        "A relative path starts at the rootdir.",
    )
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
    try:
        max_age_from_env()  # and so does a wrong SERVEX_MAX_AGE (#25)
        lock_timeout_from_env()  # and a wrong SERVEX_LOCK_TIMEOUT (#19)
    except ServexError as error:
        raise pytest.UsageError(str(error)) from error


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


_SHARED_RUN = pytest.StashKey[SharedRun]()


@pytest.hookimpl(optionalhook=True)
def pytest_configure_node(node: Any) -> None:  # noqa: ANN401  # xdist's WorkerController; xdist is optional
    """Send the run's ``SharedRun`` to a pytest-xdist worker before it starts.

    This is an xdist hook, called in the controller once per worker, a replacement for a
    crashed worker included. ``optionalhook`` lets the plugin load without xdist. A worker
    on another machine (``--tx ssh=...``) gets nothing: it cannot see the directory, so it
    starts its own containers (#19).
    """
    if not node.gateway.spec.popen:
        return
    config: pytest.Config = node.config
    run = config.stash.get(_SHARED_RUN, None)
    if run is None:
        run = SharedRun(
            directory=Path(tempfile.mkdtemp(prefix="pytest-servex-")),
            run_id=str(node.workerinput["testrunuid"]),
            owner_pid=os.getpid(),
        )
        config.stash[_SHARED_RUN] = run
    node.workerinput[WORKERINPUT_KEY] = run.as_workerinput()


def shared_run(config: pytest.Config) -> SharedRun | None:
    """Return the ``SharedRun`` the xdist controller sent to this worker, else None.

    None in a serial run, under pytest-parallex and in the xdist controller. It reads
    ``config.workerinput`` and not ``PYTEST_XDIST_WORKER``: a pytest that a test starts
    inherits the variable, and it is not a worker of this run (#19).
    """
    workerinput: Mapping[str, Any] | None = getattr(config, "workerinput", None)
    return None if workerinput is None else SharedRun.from_workerinput(workerinput)


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session: pytest.Session) -> None:
    """In the pytest-xdist controller, remove the containers the workers shared.

    xdist stops the workers in its own ``pytest_sessionfinish``. ``trylast`` runs this one
    after it, so each worker has dropped its database before the server goes. It also runs
    after Ctrl-C and after SIGTERM (#24). A controller killed with SIGKILL removes nothing:
    the containers carry its pid, so the next run's ``remove_stale`` removes them.

    Docker is asked only when a worker took a lock, so a run that never used a servex
    fixture needs no Docker here. An error becomes a warning: the tests have run (#19).
    """
    run = session.config.stash.get(_SHARED_RUN, None)
    if run is None:
        return
    del session.config.stash[_SHARED_RUN]
    try:
        if any(run.directory.iterdir()):
            remove_run(run.run_id)
    except (ServexError, OSError) as error:
        warnings.warn(
            f"pytest-servex could not remove the containers of this run: {error}",
            pytest.PytestWarning,
            stacklevel=1,
        )
    finally:
        shutil.rmtree(run.directory, ignore_errors=True)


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
def servex_postgres_server(
    servex_postgres_service: Container, pytestconfig: pytest.Config
) -> Iterator[PostgresServer]:
    """The run's Postgres server.

    If ``SERVEX_POSTGRES_URL`` is set (for example in CI, with a Postgres service), that
    server is used and nothing is started. The URL must reach a database the user may
    create databases from. Otherwise a container is started from ``servex_postgres_service``
    and removed at the end of the run.

    Under pytest-xdist one worker starts the container and the others use it. The
    controller removes it when the run ends (#19).

    Raises:
        ServexError: psycopg cannot be imported. Raised before a container starts (#12).
            Under pytest-xdist: the container failed to start in another worker, or the
            lock was not free within ``SERVEX_LOCK_TIMEOUT``.
    """
    postgres.require_psycopg()
    if url := os.environ.get(ENV_URL):
        yield PostgresServer(url=url)
        return
    if (run := shared_run(pytestconfig)) is not None:

        def start_once() -> str:
            remove_stale()
            started = start_shared(
                servex_postgres_service, run_id=run.run_id, owner_pid=run.owner_pid
            )
            return postgres.admin_url(started.endpoint(postgres.PORT))

        yield PostgresServer(url=once(run, "postgres-server", start_once))
        return
    remove_stale()
    with running(servex_postgres_service) as started:
        yield PostgresServer(url=postgres.admin_url(started.endpoint(postgres.PORT)))


def load_files(config: pytest.Config) -> tuple[Path, ...]:
    """Return the SQL files of the ini option ``servex_postgres_load``, as absolute paths.

    A relative path starts at the rootdir. The order of the option is kept (#28).

    Raises:
        ServexError: A path is not a file. Raised here, before a statement runs.
    """
    names: list[str] = config.getini(INI_LOAD)
    files = tuple(config.rootpath / name for name in names)
    for path in files:
        if not path.is_file():
            raise ServexError(f"{INI_LOAD}: {path} is not a file")
    return files


@pytest.fixture(scope="session")
def servex_postgres_prepare(pytestconfig: pytest.Config) -> Prepare | None:
    """Override this to fill the template database: run migrations, insert seed rows.

    Return a function that takes the template's URL. It runs once per run, before any
    worker database is cloned. Close every connection it opens: Postgres refuses to copy a
    template with open connections.

    The default returns None, which leaves the template empty. With the ini option
    ``servex_postgres_load`` set, the default returns a function that runs those SQL files
    in order (see ``postgres.load_sql``). An override replaces the default, so the files
    then run only if the override takes ``servex_postgres_prepare`` as an argument and
    calls it (#28).

    Raises:
        ServexError: A path in ``servex_postgres_load`` is not a file.
    """
    files = load_files(pytestconfig)
    if not files:
        return None

    def prepare(url: str) -> None:
        postgres.load_sql(url, files)

    return prepare


@pytest.fixture(scope="session")
def servex_postgres_template_name() -> str:
    """The name of the template database. Override it to use another name.

    The default is ``servex_template``. Two test suites that share one server
    (``SERVEX_POSTGRES_URL``) at the same time need two names: each run drops and creates
    its template. Use ``[a-z_][a-z0-9_]*``, at most 63 characters (#22).
    """
    return TEMPLATE_NAME


@pytest.fixture(scope="session")
def servex_postgres_template_key() -> str | None:
    """Override this to keep the template database between runs. The default is None.

    Return a string that changes when the content of the template must change, for example
    ``postgres.hash_files([Path("migrations")])``. The template is then named
    ``servex_template_<key>``. A run that finds it complete copies it and does not call
    ``servex_postgres_prepare``.

    This saves time only on a server that outlives the run (``SERVEX_POSTGRES_URL``). A
    container is new in every run, so its template is built in every run.

    - None: the template is ``servex_template``, dropped and built in every run.
    - Use ``[a-z0-9_]``, 1 to 32 characters.
    - The key must cover everything the prepare function reads: migrations, seed files,
      and the files of ``servex_postgres_load``. A change the key does not cover is not
      applied.
    - A template whose prepare function failed is dropped and built again by the next run.
    - A template of an old key is not dropped. Drop it yourself (#26).
    """
    return None


@pytest.fixture(scope="session")
def servex_postgres_worker_prefix() -> str:
    """The first part of every worker database name. Override it to use another one.

    The default is ``servex``, which gives ``servex_f0`` and ``servex_f0_analytics``. Two test
    suites that share one server at the same time need two prefixes (#22).
    """
    return WORKER_PREFIX


@pytest.fixture(scope="session")
def servex_postgres_template(
    servex_postgres_server: PostgresServer,
    servex_postgres_prepare: Prepare | None,
    servex_postgres_template_name: str,
    servex_postgres_template_key: str | None,
    pytestconfig: pytest.Config,
) -> str:
    """The name of the template database, built once per run.

    Under pytest-xdist one worker builds it and runs ``servex_postgres_prepare``. The
    others wait for it. That holds with ``SERVEX_POSTGRES_URL`` too (#19).

    With ``servex_postgres_template_key`` set, the name is ``servex_template_<key>``. A
    complete template with that name is used as it is, and ``servex_postgres_prepare`` is
    not called (#26).

    Raises:
        ValueError: ``servex_postgres_template_key`` is not ``[a-z0-9_]``, 1 to 32 characters.
        ServexError: Under pytest-xdist: ``servex_postgres_prepare`` failed in another
            worker, or the lock was not free within ``SERVEX_LOCK_TIMEOUT``.
    """

    def build() -> str:
        if servex_postgres_template_key is not None:
            name = postgres.keyed_template_name(
                servex_postgres_template_name, servex_postgres_template_key
            )
            postgres.ensure_template(servex_postgres_server, name, servex_postgres_prepare)
            return name
        template = postgres.create_empty(servex_postgres_server, servex_postgres_template_name)
        if servex_postgres_prepare is not None:
            servex_postgres_prepare(template.url)
        return template.name

    run = shared_run(pytestconfig)
    return build() if run is None else once(run, "postgres-template", build)


@pytest.fixture(scope="session")
def servex_postgres(
    servex_postgres_server: PostgresServer,
    servex_postgres_template: str,
    servex_postgres_worker_prefix: str,
    worker_id: str,
) -> Iterator[PostgresDatabase]:
    """This worker's own database, a copy of the template. Dropped when the worker ends."""
    name = postgres.worker_database_name(servex_postgres_worker_prefix, worker_id)
    database = postgres.clone(servex_postgres_server, servex_postgres_template, name)
    try:
        yield database
    finally:
        postgres.drop(servex_postgres_server, name)


@pytest.fixture(scope="session")
def servex_postgres_factory(
    servex_postgres_server: PostgresServer,
    servex_postgres_template: str,
    servex_postgres_worker_prefix: str,
    worker_id: str,
) -> Iterator[MakeDatabase]:
    """A function that makes one more database for this worker: ``make(name, template=None)``.

    For an app with a second database (tenant, analytics, replica).
    ``make("analytics")`` creates ``servex_<worker>_analytics``, for example
    ``servex_f0_analytics``, and returns it as a ``PostgresDatabase``. Every database it
    made is dropped when the worker ends.

    - ``template=None`` copies the run's template, the one ``servex_postgres_prepare``
      filled. So the new database starts like ``servex_postgres``.
    - ``template="other"`` copies the database ``other`` on the same server. You create
      and fill it, and it must have no open connections.
    - A second call with the same ``name`` returns the same database and copies nothing.
      Rows written since the first call stay. With another ``template`` it raises
      ``ServexError`` (#22).
    """
    made: dict[str, _Made] = {}

    def make(name: str, template: str | None = None) -> PostgresDatabase:
        source = servex_postgres_template if template is None else template
        if (found := made.get(name)) is not None:
            if found.template != source:
                raise ServexError(
                    f"database {name!r} was made from template {found.template!r}, "
                    f"and this call asks for {source!r}. Use another name."
                )
            return found.database
        full_name = postgres.named_database_name(servex_postgres_worker_prefix, worker_id, name)
        made[name] = _Made(source, postgres.clone(servex_postgres_server, source, full_name))
        return made[name].database

    try:
        yield make
    finally:
        for item in made.values():
            postgres.drop(servex_postgres_server, item.database.name)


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
def servex_valkey_server(
    servex_valkey_service: Container, pytestconfig: pytest.Config
) -> Iterator[ValkeyServer]:
    """The run's Valkey server.

    If ``SERVEX_VALKEY_URL`` is set (``redis://[:password@]host:port``), that server is used
    and nothing is started. Otherwise a container is started from ``servex_valkey_service``
    and removed at the end of the run.

    Under pytest-xdist one worker starts the container and the others use it. The
    controller removes it when the run ends (#19).

    Raises:
        ServexError: Under pytest-xdist: the container failed to start in another worker,
            or the lock was not free within ``SERVEX_LOCK_TIMEOUT``.
    """
    if url := os.environ.get(ENV_VALKEY_URL):
        yield ValkeyServer(url=url)
        return
    if (run := shared_run(pytestconfig)) is not None:

        def start_once() -> str:
            remove_stale()
            started = start_shared(
                servex_valkey_service, run_id=run.run_id, owner_pid=run.owner_pid
            )
            return valkey.url_for(started.endpoint(valkey.PORT))

        yield ValkeyServer(url=once(run, "valkey-server", start_once))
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


@pytest.fixture(scope="session")
def servex_mysql_settings() -> Settings:
    """MySQL or MariaDB server settings to add to the container. Override it to set some.

    A mapping of setting name to value, for example ``{"max_connections": 500}``. Each entry
    becomes ``--name=value``; ``True`` and ``False`` become ``ON`` and ``OFF``. The default is
    empty (#29).
    """
    return {}


@pytest.fixture(scope="session")
def servex_mysql_service(servex_mysql_settings: Settings) -> Container:
    """The container the run's MySQL server starts from. Override it to change the server.

    The default is ``mysql.MYSQL`` (``mysql:8.4``) with ``SERVEX_MYSQL_IMAGE`` applied. A
    MariaDB image (``mariadb:11.4``) gets ``MARIADB_ROOT_PASSWORD``, the variable that image
    reads. With ``SERVEX_MYSQL_URL`` set no container starts and this value is not used.
    Override it the way ``servex_postgres_service`` is overridden (#29).
    """
    service = mysql.MYSQL
    if os.environ.get(ENV_MYSQL_URL):
        return service
    if image := os.environ.get(ENV_MYSQL_IMAGE):
        service = mysql.mysql_image(image, image_env(image))
    return mysql.with_settings(service, servex_mysql_settings)


@pytest.fixture(scope="session")
def servex_mysql_server(
    servex_mysql_service: Container, pytestconfig: pytest.Config
) -> Iterator[MysqlServer]:
    """The run's MySQL or MariaDB server.

    If ``SERVEX_MYSQL_URL`` is set (``mysql://user:password@host:port``), that server is used
    and nothing is started. The user must be allowed to create and drop databases. Otherwise
    a container is started from ``servex_mysql_service`` and removed at the end of the run.

    Under pytest-xdist one worker starts the container and the others use it. The
    controller removes it when the run ends (#29).

    Raises:
        ServexError: PyMySQL cannot be imported. Raised before a container starts.
            Under pytest-xdist: the container failed to start in another worker, or the
            lock was not free within ``SERVEX_LOCK_TIMEOUT``.
    """
    mysql.require_pymysql()
    if url := os.environ.get(ENV_MYSQL_URL):
        yield MysqlServer(url=url)
        return
    if (run := shared_run(pytestconfig)) is not None:

        def start_once() -> str:
            remove_stale()
            started = start_shared(
                servex_mysql_service,
                run_id=run.run_id,
                owner_pid=run.owner_pid,
                timeout=MYSQL_START_TIMEOUT,
            )
            return mysql.server_url(started.endpoint(mysql.PORT))

        yield MysqlServer(url=once(run, "mysql-server", start_once))
        return
    remove_stale()
    with running(servex_mysql_service, timeout=MYSQL_START_TIMEOUT) as started:
        yield MysqlServer(url=mysql.server_url(started.endpoint(mysql.PORT)))


@pytest.fixture(scope="session")
def servex_mysql_prepare() -> Prepare | None:
    """Override this to fill each worker database: run migrations, insert seed rows.

    Return a function that takes a database URL (``mysql://root:servex@host:port/name``).
    The default returns None, which leaves the database empty.

    MySQL cannot copy a database the way Postgres copies a template. So the function runs
    once per worker, on that worker's database, and again before each test that requests
    ``servex_mysql_clean``. With 4 workers, the migrations run 4 times (#29).
    """
    return None


@pytest.fixture(scope="session")
def servex_mysql_worker_prefix() -> str:
    """The first part of every worker database name. Override it to use another one.

    The default is ``servex``, which gives ``servex_f0``. Two test suites that share one
    server (``SERVEX_MYSQL_URL``) at the same time need two prefixes (#29).
    """
    return WORKER_PREFIX


@pytest.fixture(scope="session")
def servex_mysql(
    servex_mysql_server: MysqlServer,
    servex_mysql_prepare: Prepare | None,
    servex_mysql_worker_prefix: str,
    worker_id: str,
) -> Iterator[MysqlDatabase]:
    """This worker's own database, filled by ``servex_mysql_prepare``. Dropped when the worker ends.

    The database is created empty and ``servex_mysql_prepare`` runs on it, once per worker.
    A database with that name from a killed run is dropped first (#29).
    """
    name = mysql.worker_database_name(servex_mysql_worker_prefix, worker_id)
    database = mysql.create_empty(servex_mysql_server, name)
    try:
        if servex_mysql_prepare is not None:
            servex_mysql_prepare(database.url)
        yield database
    finally:
        mysql.drop(servex_mysql_server, name)


@pytest.fixture
def servex_mysql_clean(
    servex_mysql_server: MysqlServer,
    servex_mysql_prepare: Prepare | None,
    servex_mysql: MysqlDatabase,
) -> MysqlDatabase:
    """This worker's database, dropped, created and filled again before the test.

    Use it instead of ``servex_mysql`` when tests must not see each other's rows. It runs
    ``servex_mysql_prepare`` before every test, the first one included. That costs one
    migration run per test: with slow migrations, request ``servex_mysql`` and roll back a
    transaction in each test instead. Connections that were open on the database fail at
    their next statement: create engines and pools inside the test (#29).
    """
    database = mysql.create_empty(servex_mysql_server, servex_mysql.name)
    if servex_mysql_prepare is not None:
        servex_mysql_prepare(database.url)
    return database
