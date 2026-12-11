"""End-to-end tests: real Docker, real Postgres, the plugin run by an inner pytest."""

from __future__ import annotations

from typing import Any

import pytest

from pytest_servex import ServexError, lifecycle, postgres, running
from pytest_servex._engine import Engine
from pytest_servex.postgres import PostgresServer
from tests.docker_available import needs_docker

pytestmark = needs_docker

# The inner suite: prepare creates a table and records each call; every test inserts a row
# and records which database it saw. Two tests seeing an empty table proves each worker
# database starts as a copy of the template, not as a shared database.
INNER_CONFTEST = """
import os
from pathlib import Path

import psycopg
import pytest

LOG = Path(os.environ["SERVEX_TEST_LOG"])


@pytest.fixture(scope="session")
def servex_postgres_prepare():
    def prepare(url):
        with LOG.open("a") as f:
            f.write("prepare\\n")
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute("CREATE TABLE item (id serial PRIMARY KEY, worker text)")
    return prepare
"""

INNER_TESTS = """
import os
from pathlib import Path

import psycopg
import pytest

LOG = Path(os.environ["SERVEX_TEST_LOG"])


@pytest.mark.parametrize("n", range(4))
def test_insert(servex_postgres, n):
    with psycopg.connect(servex_postgres.url, autocommit=True) as conn:
        before = conn.execute("SELECT count(*) FROM item").fetchone()[0]
        conn.execute("INSERT INTO item (worker) VALUES (%s)", (servex_postgres.name,))
    with LOG.open("a") as f:
        f.write(f"test {servex_postgres.name} {before}\\n")
"""


def _servex_containers() -> frozenset[str]:
    """Ids of the servex containers on the host. Other runs may start or stop theirs."""
    with Engine() as engine:
        found: list[Any] = engine.call(
            "GET", "/containers/json", query={"filters": f'{{"label": ["{lifecycle.LABEL}"]}}'}
        )
    return frozenset(c["Id"] for c in found)


def _run(pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, *args: str) -> list[str]:
    log = pytester.path / "servex.log"
    pytester.makeconftest(INNER_CONFTEST)
    pytester.makepyfile(test_inner=INNER_TESTS)
    monkeypatch.setenv("SERVEX_TEST_LOG", str(log))
    result = pytester.runpytest_subprocess(*args)
    result.assert_outcomes(passed=4)
    return log.read_text().splitlines()


def test_serial_run_uses_one_database(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = _servex_containers()
    # no:xdist too: with xdist loaded and no -n, the worker id is "master", not "main".
    lines = _run(pytester, monkeypatch, "-p", "no:parallex", "-p", "no:xdist")
    assert lines.count("prepare") == 1
    tests = [line for line in lines if line.startswith("test ")]
    assert {line.split()[1] for line in tests} == {"servex_main"}
    assert sorted(int(line.split()[2]) for line in tests) == [0, 1, 2, 3]
    assert not _servex_containers() - before  # removed at session end


def test_parallex_fork_shares_container_and_template(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    lines = _run(pytester, monkeypatch, "--parallel=fork", "--parallel-workers=2")
    assert lines.count("prepare") == 1  # template built once, in the controller
    tests = [line.split() for line in lines if line.startswith("test ")]
    workers = {name for _, name, _ in tests}
    assert workers <= {"servex_f0", "servex_f1"}
    for worker in workers:
        counts = sorted(int(count) for _, name, count in tests if name == worker)
        assert counts == list(range(len(counts)))  # each worker starts from the empty template


def test_objects_of_a_dead_run_are_removed() -> None:
    # 999999999 is above pid_max: never a live process.
    dead = {**lifecycle.run_labels(), lifecycle.LABEL_PID: "999999999"}
    with Engine() as engine:
        engine.call("POST", "/volumes/create", body={"Name": "servex_dead_v", "Labels": dead})
        net = engine.call(
            "POST", "/networks/create", body={"Name": "servex_dead_n", "Labels": dead}
        )
        ctr = engine.call(
            "POST",
            "/containers/create",
            body={"Image": "alpine:3", "Cmd": ["sleep", "300"], "Labels": dead},
        )
    assert lifecycle.remove_stale() >= 3
    with Engine() as engine:
        for path in (
            f"/containers/{ctr['Id']}/json",
            f"/networks/{net['Id']}",
            "/volumes/servex_dead_v",
        ):
            with pytest.raises(LookupError):
                engine.call("GET", path)


INNER_CLEAN = """
import psycopg
import pytest


@pytest.fixture(scope="session")
def servex_postgres_prepare():
    def prepare(url):
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute("CREATE TABLE item (id int)")
            conn.execute("INSERT INTO item VALUES (1)")  # seed row
    return prepare


@pytest.mark.parametrize("n", range(3))
def test_sees_only_the_seed(servex_postgres_clean, n):
    with psycopg.connect(servex_postgres_clean.url, autocommit=True) as conn:
        assert conn.execute("SELECT count(*) FROM item").fetchone()[0] == 1
        conn.execute("INSERT INTO item VALUES (2)")
"""


def test_clean_fixture_resets_between_tests(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(test_inner=INNER_CLEAN)
    pytester.runpytest_subprocess("-p", "no:parallex").assert_outcomes(passed=3)


INNER_DIRTY_THEN_CLEAN = """
import psycopg


def test_dirty(servex_postgres):
    with psycopg.connect(servex_postgres.url, autocommit=True) as conn:
        conn.execute("CREATE TABLE t (x int)")


def test_clean(servex_postgres_clean):
    with psycopg.connect(servex_postgres_clean.url, autocommit=True) as conn:
        found = conn.execute("SELECT count(*) FROM pg_tables WHERE tablename = 't'").fetchone()
    assert found == (0,)
"""


def test_clean_fixture_resets_after_a_servex_postgres_test(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(test_inner=INNER_DIRTY_THEN_CLEAN)
    pytester.runpytest_subprocess("-p", "no:parallex").assert_outcomes(passed=2)  # (#5)


INNER_VERSION = """
import psycopg


def test_server_answers(servex_postgres):
    with psycopg.connect(servex_postgres.url) as conn:
        assert conn.execute("SELECT 1").fetchone() == (1,)
"""


def test_postgres_image_without_a_version_in_the_tag(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    # postgres:latest is Postgres 18 or newer: the data path comes from its config (#8).
    monkeypatch.setenv("SERVEX_POSTGRES_IMAGE", "postgres:latest")
    pytester.makepyfile(test_inner=INNER_VERSION)
    pytester.runpytest_subprocess("-p", "no:parallex").assert_outcomes(passed=1)


INNER_LOCKS = """
import psycopg


def test_setting_reaches_the_server(servex_postgres):
    with psycopg.connect(servex_postgres.url) as conn:
        found = conn.execute("SHOW max_locks_per_transaction").fetchone()
    assert found == ("256",)
"""


def test_server_args_reach_the_server(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SERVEX_POSTGRES_ARGS", "-c max_locks_per_transaction=256")
    pytester.makepyfile(test_inner=INNER_LOCKS)
    pytester.runpytest_subprocess("-p", "no:parallex").assert_outcomes(passed=1)  # (#17)


OVERRIDE_CONFTEST = """
from dataclasses import replace

import pytest


@pytest.fixture(scope="session")
def servex_postgres_service(servex_postgres_service):
    command = (*servex_postgres_service.command, "-c", "max_locks_per_transaction=321")
    return replace(servex_postgres_service, command=command)
"""

INNER_OVERRIDE = """
import psycopg


def test_override_reaches_the_server(servex_postgres):
    with psycopg.connect(servex_postgres.url) as conn:
        found = conn.execute("SHOW max_locks_per_transaction").fetchone()
    assert found == ("321",)
"""


def test_postgres_service_can_be_overridden_in_a_conftest(pytester: pytest.Pytester) -> None:
    pytester.makeconftest(OVERRIDE_CONFTEST)
    pytester.makepyfile(test_inner=INNER_OVERRIDE)
    pytester.runpytest_subprocess("-p", "no:parallex").assert_outcomes(passed=1)  # (#18)


SETTINGS_CONFTEST = """
import pytest


@pytest.fixture(scope="session")
def servex_postgres_settings():
    return {"max_locks_per_transaction": 321, "log_checkpoints": True}
"""

INNER_SETTINGS = """
import psycopg


def test_settings_reach_the_server(servex_postgres):
    with psycopg.connect(servex_postgres.url) as conn:
        locks = conn.execute("SHOW max_locks_per_transaction").fetchone()
        logged = conn.execute("SHOW log_checkpoints").fetchone()
    assert (locks, logged) == (("321",), ("on",))
"""


def test_postgres_settings_fixture_reaches_the_server(pytester: pytest.Pytester) -> None:
    pytester.makeconftest(SETTINGS_CONFTEST)
    pytester.makepyfile(test_inner=INNER_SETTINGS)
    pytester.runpytest_subprocess("-p", "no:parallex").assert_outcomes(passed=1)  # (#18)


def _statements_of(conn: Any, name: str) -> list[str]:
    found = conn.execute(
        "SELECT query FROM pg_stat_statements WHERE query LIKE %s", (f'CREATE DATABASE "{name}"%',)
    ).fetchall()
    return [row[0] for row in found]


def test_clone_copies_the_template_with_file_copy_on_postgres_17() -> None:
    import psycopg

    # pg_stat_statements records the statement the server ran, so the test reads the
    # STRATEGY clause from the server and not from the code under test (#20).
    service = postgres.with_settings(
        postgres.POSTGRES, {"shared_preload_libraries": "pg_stat_statements"}
    )
    with running(service) as started:
        server = PostgresServer(url=postgres.admin_url(started.endpoint(postgres.PORT)))
        template = postgres.create_empty(server, "tpl")
        with psycopg.connect(template.url, autocommit=True) as conn:
            conn.execute("CREATE TABLE item (id int)")
            conn.execute("INSERT INTO item VALUES (1), (2)")
        with psycopg.connect(server.url, autocommit=True) as conn:
            conn.execute("CREATE EXTENSION pg_stat_statements")
        copy = postgres.clone(server, "tpl", "copy_default")
        logged = postgres.clone(server, "tpl", "copy_wal", strategy="WAL_LOG")
        for database in (copy, logged):
            with psycopg.connect(database.url) as conn:
                assert conn.execute("SELECT count(*) FROM item").fetchone() == (2,)
        with psycopg.connect(server.url) as conn:
            assert _statements_of(conn, "copy_default") == [
                'CREATE DATABASE "copy_default" TEMPLATE "tpl" STRATEGY = FILE_COPY'
            ]
            assert _statements_of(conn, "copy_wal") == [
                'CREATE DATABASE "copy_wal" TEMPLATE "tpl" STRATEGY = WAL_LOG'
            ]


FACTORY_CONFTEST = """
import psycopg
import pytest


@pytest.fixture(scope="session")
def servex_postgres_prepare():
    def prepare(url):
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute("CREATE TABLE item (id int)")
    return prepare
"""

INNER_FACTORY = """
import os
from pathlib import Path

import psycopg
import pytest

from pytest_servex import ServexError, postgres


def _tables(database):
    with psycopg.connect(database.url) as conn:
        found = conn.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        return sorted(row[0] for row in found)


def test_default_template_is_the_run_template(servex_postgres, servex_postgres_factory):
    analytics = servex_postgres_factory("analytics")
    assert analytics.name == servex_postgres.name + "_analytics"
    assert analytics.name != servex_postgres.name
    assert _tables(analytics) == ["item"]
    with psycopg.connect(analytics.url, autocommit=True) as conn:
        conn.execute("INSERT INTO item VALUES (1)")
    with psycopg.connect(servex_postgres.url) as conn:
        assert conn.execute("SELECT count(*) FROM item").fetchone() == (0,)


def test_same_name_gives_the_same_database(servex_postgres_factory):
    again = servex_postgres_factory("analytics")
    with psycopg.connect(again.url) as conn:
        assert conn.execute("SELECT count(*) FROM item").fetchone() == (1,)
    with pytest.raises(ServexError, match="was made from template"):
        servex_postgres_factory("analytics", template="postgres")


def test_another_template(servex_postgres_server, servex_postgres_factory):
    source = postgres.create_empty(servex_postgres_server, "tenant_source")
    with psycopg.connect(source.url, autocommit=True) as conn:
        conn.execute("CREATE TABLE tenant (id int)")
    tenant = servex_postgres_factory("tenant", template="tenant_source")
    assert _tables(tenant) == ["tenant"]
    postgres.drop(servex_postgres_server, "tenant_source")


def test_record_names(servex_postgres_server, servex_postgres_factory):
    names = [
        servex_postgres_factory("analytics").name,
        servex_postgres_factory("tenant", template="tenant_source").name,
    ]
    Path(os.environ["SERVEX_TEST_LOG"]).write_text(
        servex_postgres_server.url + "\\n" + "\\n".join(names)
    )
"""


def test_factory_makes_and_drops_named_databases(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    import psycopg

    # The inner run uses the outer server, so the outer test can look after the inner
    # session ended: the factory's databases must be gone, the server still there (#22).
    log = pytester.path / "servex.log"
    monkeypatch.setenv("SERVEX_TEST_LOG", str(log))
    pytester.makeconftest(FACTORY_CONFTEST)
    pytester.makepyfile(test_inner=INNER_FACTORY)
    with running(postgres.POSTGRES) as started:
        url = postgres.admin_url(started.endpoint(postgres.PORT))
        monkeypatch.setenv("SERVEX_POSTGRES_URL", url)
        result = pytester.runpytest_subprocess("-p", "no:parallex", "-p", "no:xdist")
        result.assert_outcomes(passed=4)
        _, *names = log.read_text().splitlines()
        assert names == ["servex_main_analytics", "servex_main_tenant"]
        with psycopg.connect(url) as conn:
            left = conn.execute(
                "SELECT datname FROM pg_database WHERE datname LIKE 'servex_main%'"
            ).fetchall()
    assert left == []


NAMES_CONFTEST = """
import pytest


@pytest.fixture(scope="session")
def servex_postgres_template_name():
    return "billing_template"


@pytest.fixture(scope="session")
def servex_postgres_worker_prefix():
    return "billing"
"""

INNER_NAMES = """
def test_names(servex_postgres, servex_postgres_template, servex_postgres_factory):
    assert servex_postgres_template == "billing_template"
    assert servex_postgres.name == "billing_main"
    assert servex_postgres_factory("audit").name == "billing_main_audit"
"""


def test_template_name_and_worker_prefix_can_be_overridden(pytester: pytest.Pytester) -> None:
    pytester.makeconftest(NAMES_CONFTEST)
    pytester.makepyfile(test_inner=INNER_NAMES)
    result = pytester.runpytest_subprocess("-p", "no:parallex", "-p", "no:xdist")
    result.assert_outcomes(passed=1)  # (#22)


INNER_FACTORY_WORKERS = """
import os
from pathlib import Path

import pytest


@pytest.mark.parametrize("n", range(4))
def test_name(servex_postgres_factory, worker_id, n):
    name = servex_postgres_factory("analytics").name
    assert name == f"servex_{worker_id}_analytics"
    with Path(os.environ["SERVEX_TEST_LOG"]).open("a") as f:
        f.write(name + "\\n")
"""


def test_factory_names_differ_per_parallex_worker(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = pytester.path / "servex.log"
    monkeypatch.setenv("SERVEX_TEST_LOG", str(log))
    pytester.makepyfile(test_inner=INNER_FACTORY_WORKERS)
    result = pytester.runpytest_subprocess("--parallel=fork", "--parallel-workers=2")
    result.assert_outcomes(passed=4)
    assert set(log.read_text().split()) <= {"servex_f0_analytics", "servex_f1_analytics"}  # (#22)


SCHEMA_SQL = """
CREATE TABLE item (id int PRIMARY KEY, label text);
CREATE INDEX item_label ON item (label);
"""

SEED_SQL = """
INSERT INTO item VALUES (1, '100% of a; b');
INSERT INTO item VALUES (2, 'two');
"""

INNER_LOAD = """
import psycopg


def test_files_ran_in_order(servex_postgres):
    with psycopg.connect(servex_postgres.url) as conn:
        found = conn.execute("SELECT id, label FROM item ORDER BY id").fetchall()
    assert found == [(1, "100% of a; b"), (2, "two")]
"""


def _load_ini(pytester: pytest.Pytester, files: str) -> None:
    pytester.makeini(f"[pytest]\nservex_postgres_load = {files}\n")


def test_load_option_runs_the_sql_files_in_order(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    # seed.sql needs the table of schema.sql, so a wrong order fails. The clone then proves
    # that every connection to the template was closed (#28).
    sql = pytester.mkdir("sql")
    (sql / "schema.sql").write_text(SCHEMA_SQL)
    (sql / "seed.sql").write_text(SEED_SQL)
    (sql / "empty.sql").write_text("\n")
    _load_ini(pytester, "sql/schema.sql sql/empty.sql sql/seed.sql")
    tests = pytester.mkdir("tests")
    (tests / "test_inner.py").write_text(INNER_LOAD)
    # Run from a subdirectory: the paths start at the rootdir, not at the current directory.
    monkeypatch.chdir(tests)
    result = pytester.runpytest_subprocess("-p", "no:parallex", "test_inner.py")
    result.assert_outcomes(passed=1)


INNER_ANY = """
def test_any(servex_postgres):
    pass
"""


def test_a_failing_sql_file_is_named_and_rolled_back(pytester: pytest.Pytester) -> None:
    import psycopg

    good = pytester.path / "good.sql"
    good.write_text("CREATE TABLE kept (id int);")
    bad = pytester.path / "bad.sql"
    bad.write_text("CREATE TABLE half (id int);\nSELECT * FROM no_such_table;")
    with running(postgres.POSTGRES) as started:
        server = PostgresServer(url=postgres.admin_url(started.endpoint(postgres.PORT)))
        template = postgres.create_empty(server, "tpl")
        with pytest.raises(ServexError, match="no_such_table") as raised:
            postgres.load_sql(template.url, [good, bad])
        assert str(bad) in str(raised.value)
        with psycopg.connect(template.url) as conn:
            tables = conn.execute(
                "SELECT tablename FROM pg_tables WHERE schemaname = 'public'"
            ).fetchall()
        assert tables == [("kept",)]  # good.sql is committed, bad.sql left nothing
        postgres.clone(server, "tpl", "copy")  # no connection to the template is left open


def test_a_missing_sql_file_is_an_error_that_names_it(pytester: pytest.Pytester) -> None:
    _load_ini(pytester, "nowhere.sql")
    pytester.makepyfile(test_inner=INNER_ANY)
    result = pytester.runpytest_subprocess("-p", "no:parallex")
    result.assert_outcomes(errors=1)
    result.stdout.fnmatch_lines(["*ServexError: servex_postgres_load: *nowhere.sql is not a file"])


LOAD_OVERRIDE_CONFTEST = """
import psycopg
import pytest


@pytest.fixture(scope="session")
def servex_postgres_prepare():
    def prepare(url):
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute("CREATE TABLE from_override (id int)")
    return prepare
"""

INNER_LOAD_OVERRIDE = """
import psycopg


def test_only_the_override_ran(servex_postgres):
    with psycopg.connect(servex_postgres.url) as conn:
        found = conn.execute("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
        assert found.fetchall() == [("from_override",)]
"""


def test_a_prepare_override_wins_over_the_load_option(pytester: pytest.Pytester) -> None:
    (pytester.path / "schema.sql").write_text(SCHEMA_SQL)
    _load_ini(pytester, "schema.sql")
    pytester.makeconftest(LOAD_OVERRIDE_CONFTEST)
    pytester.makepyfile(test_inner=INNER_LOAD_OVERRIDE)
    pytester.runpytest_subprocess("-p", "no:parallex").assert_outcomes(passed=1)  # (#28)
