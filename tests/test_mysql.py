"""MySQL and MariaDB: one server per run and one database per worker (#29)."""

from __future__ import annotations

import json
import socket
import threading
from collections.abc import Iterator
from contextlib import closing
from typing import Any

import pytest

from pytest_servex import MARIADB, MYSQL, lifecycle, mysql, running
from pytest_servex._engine import Engine
from pytest_servex.mysql import MysqlDatabase, MysqlServer
from tests.docker_available import needs_docker

IMAGES = ("mysql:8.4", "mariadb:11.4")
START_TIMEOUT = 180.0


def test_both_services_turn_durability_off_and_keep_data_on_tmpfs() -> None:
    for service in (MYSQL, MARIADB):
        assert "--innodb-flush-log-at-trx-commit=0" in service.command
        assert "--sync-binlog=0" in service.command
        assert "--skip-log-bin" in service.command
        assert not service.command[0].startswith("mysql")  # flags only: the image adds its server
        assert [mount.target for mount in service.mounts] == ["/var/lib/mysql"]


def test_each_image_gets_the_password_variable_it_reads() -> None:
    assert dict(MYSQL.env) == {"MYSQL_ROOT_PASSWORD": "servex"}
    assert dict(MARIADB.env) == {"MARIADB_ROOT_PASSWORD": "servex"}
    assert dict(mysql.mysql_image("mysql:9").env) == {"MYSQL_ROOT_PASSWORD": "servex"}
    assert dict(mysql.mysql_image("mariadb:11.8").env) == {"MARIADB_ROOT_PASSWORD": "servex"}
    assert mysql.mysql_image("mariadb:11.8").image == "mariadb:11.8"
    assert mysql.mysql_image("mariadb:11.8").command == MYSQL.command


@pytest.mark.parametrize(
    ("image", "env", "expected"),
    [
        ("mysql:8.4", ("MYSQL_MAJOR=8.4",), False),
        ("mariadb:11.4", (), True),
        ("registry.example/mirror/mariadb:lts", (), True),
        ("mariadb.example/library/mysql:8.4", (), False),  # the registry host does not count
        ("registry.example/team/db:1", ("MARIADB_VERSION=1:11.4.14",), True),
        ("percona:8", (), False),
    ],
)
def test_is_mariadb_reads_the_image_environment_then_the_name(
    image: str, env: tuple[str, ...], *, expected: bool
) -> None:
    assert mysql.is_mariadb(image, env) is expected


def test_with_settings_adds_flags_after_the_defaults() -> None:
    service = mysql.with_settings(MYSQL, {"max_connections": 500, "local-infile": True, "x": False})
    assert service.command == (
        *MYSQL.command,
        "--max_connections=500",
        "--local-infile=ON",
        "--x=OFF",
    )


def test_urls_and_fields() -> None:
    server = MysqlServer(url="mysql://root:p%40ss@db.example:3307")
    assert (server.host, server.port, server.user, server.password) == (
        "db.example",
        3307,
        "root",
        "p@ss",
    )
    database = MysqlDatabase(name="servex_f0", url=server.database_url("servex_f0"))
    assert database.url == "mysql://root:p%40ss@db.example:3307/servex_f0"
    assert database.sqlalchemy_url() == "mysql+pymysql://root:p%40ss@db.example:3307/servex_f0"
    assert database.sqlalchemy_url("asyncmy").startswith("mysql+asyncmy://")
    assert (database.host, database.port, database.user, database.password) == (
        "db.example",
        3307,
        "root",
        "p@ss",
    )
    assert mysql.url_fields(database.url).database == "servex_f0"
    assert mysql.url_fields("mysql://h").port == 3306
    assert mysql.url_fields("mysql://h").database == ""


def test_database_names() -> None:
    assert mysql.worker_database_name("servex", "gw1") == "servex_gw1"
    assert mysql.worker_database_name("servex", "main") == "servex_main"
    assert mysql.check_identifier("a" * 64) == "a" * 64
    for bad in ("", "a" * 65, "Upper", "a`b", "a-b", "1a"):
        with pytest.raises(ValueError, match="database name"):
            mysql.check_identifier(bad)


def _serve_once(payload: bytes) -> tuple[int, threading.Thread]:
    """Listen on a free local port and send ``payload`` to the first client."""
    listener = socket.create_server(("127.0.0.1", 0))

    def serve() -> None:
        with listener:
            client, _ = listener.accept()
            with client:
                client.sendall(payload)

    thread = threading.Thread(target=serve, daemon=True)
    thread.start()
    return listener.getsockname()[1], thread


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (b"\x4a\x00\x00\x00\x0a8.4.13\x00", True),  # the start of a real MySQL 8.4 handshake
        (b"\x45\x00\x00\x00\xffj\x04Host is not allowed", False),  # an error packet
        (b"", False),  # Docker's port proxy: it accepts and then closes
        (b"+OK\r\n", False),  # another service, with byte 10 where the version is
    ],
)
def test_greets_reads_the_handshake_packet(payload: bytes, *, expected: bool) -> None:
    port, thread = _serve_once(payload)
    assert mysql.greets("127.0.0.1", port) is expected
    thread.join(timeout=5)


def test_greets_is_false_when_nothing_listens() -> None:
    with socket.create_server(("127.0.0.1", 0)) as listener:
        port = listener.getsockname()[1]
    assert mysql.greets("127.0.0.1", port, timeout=0.5) is False


# Loaded with ``-p``, so before the entry-point plugins: ``import pymysql`` then raises
# ImportError, as it does when the ``mysql`` extra is not installed.
BLOCK_PYMYSQL = """
import sys

sys.modules["pymysql"] = None
"""

INNER_NO_MYSQL = """
import pytest_servex


def test_plugin_is_loaded(pytestconfig):
    assert pytestconfig.pluginmanager.hasplugin("servex")
    assert pytest_servex.MYSQL.image
"""

INNER_ONE = """
def test_database(servex_mysql):
    pass


def test_plain():
    pass
"""


def test_plugin_loads_without_pymysql(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(block_pymysql=BLOCK_PYMYSQL, test_inner=INNER_NO_MYSQL)
    result = pytester.runpytest_subprocess(
        "-p", "block_pymysql", "-p", "no:parallex", "-W", "error"
    )
    result.assert_outcomes(passed=1)


def test_mysql_fixture_without_pymysql_names_the_extra(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(block_pymysql=BLOCK_PYMYSQL, test_inner=INNER_ONE)
    result = pytester.runpytest_subprocess("-p", "block_pymysql", "-p", "no:parallex")
    result.assert_outcomes(passed=1, errors=1)
    assert "pytest-servex[mysql]" in "\n".join(result.outlines)


def test_a_mysql_test_gets_the_servex_marker(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(test_inner=INNER_ONE)
    result = pytester.runpytest_subprocess(
        "-p", "no:parallex", "--collect-only", "-q", "-m", "servex"
    )
    assert result.ret == 0
    collected = {line.split("::")[1] for line in result.outlines if "::" in line}
    assert collected == {"test_database"}


def test_missing_docker_is_a_skip_with_the_variable(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("pymysql")
    monkeypatch.setenv("DOCKER_HOST", "unix:///nonexistent/servex-test/docker.sock")
    monkeypatch.setenv("SERVEX_MISSING", "skip")
    monkeypatch.delenv("SERVEX_MYSQL_URL", raising=False)
    pytester.makepyfile(test_inner=INNER_ONE)
    result = pytester.runpytest_subprocess("-rs", "-p", "no:parallex")
    result.assert_outcomes(passed=1, skipped=1)


# The inner suite. prepare writes one line per call and makes a table. Each test writes
# its database, the rows it found there, the server URL, and the durability settings.
INNER_CONFTEST = """
import os
from contextlib import closing
from pathlib import Path

import pytest

from pytest_servex import mysql

LOG = Path(os.environ["SERVEX_TEST_LOG"])


@pytest.fixture(scope="session")
def servex_mysql_prepare():
    def prepare(url):
        with LOG.open("a") as f:
            f.write(f"prepare {mysql.url_fields(url).database}\\n")
        mysql.execute(url, "CREATE TABLE item (id int AUTO_INCREMENT PRIMARY KEY, worker text)")
    return prepare


def insert(database):
    with closing(mysql.connect(database.url)) as conn, conn.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM item")
        (before,) = cursor.fetchone()
        cursor.execute("INSERT INTO item (worker) VALUES (%s)", (database.name,))
    return before
"""

INNER_TESTS = """
import os
from contextlib import closing
from pathlib import Path

import pytest

from conftest import insert
from pytest_servex import mysql

LOG = Path(os.environ["SERVEX_TEST_LOG"])


@pytest.mark.parametrize("n", range(4))
def test_insert(servex_mysql, servex_mysql_server, n):
    before = insert(servex_mysql)
    with closing(mysql.connect(servex_mysql_server.url)) as conn, conn.cursor() as cursor:
        cursor.execute(
            "SELECT version(), @@log_bin, @@sync_binlog, @@innodb_flush_log_at_trx_commit"
        )
        version, log_bin, sync_binlog, flush = cursor.fetchone()
    flavor = "mariadb" if "MariaDB" in version else "mysql"
    with LOG.open("a") as f:
        f.write(
            f"test {servex_mysql.name} {before} {servex_mysql_server.url} {flavor} "
            f"{log_bin}{sync_binlog}{flush}\\n"
        )
"""

INNER_CLEAN = """
import pytest

from conftest import insert


def test_dirty(servex_mysql):
    assert insert(servex_mysql) == 0


@pytest.mark.parametrize("n", range(2))
def test_sees_no_rows(servex_mysql_clean, servex_mysql, n):
    assert servex_mysql_clean == servex_mysql
    assert insert(servex_mysql_clean) == 0
"""

SETTINGS_CONFTEST = """
import pytest


@pytest.fixture(scope="session")
def servex_mysql_settings():
    return {"max_connections": 77, "sync-binlog": 5}
"""

INNER_SETTINGS = """
from contextlib import closing

from pytest_servex import mysql


def test_settings_reach_the_server(servex_mysql):
    with closing(mysql.connect(servex_mysql.url)) as conn, conn.cursor() as cursor:
        cursor.execute("SELECT @@max_connections, @@sync_binlog")
        assert cursor.fetchone() == (77, 5)  # 5 replaces the default flag --sync-binlog=0
"""


def _servex_containers() -> frozenset[str]:
    """Ids of the servex containers on the host. Other runs may start or stop theirs."""
    filters = json.dumps({"label": [lifecycle.LABEL]})
    with Engine() as engine:
        found: list[Any] = engine.call("GET", "/containers/json", query={"filters": filters})
    return frozenset(c["Id"] for c in found)


def _run(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, *args: str
) -> tuple[pytest.RunResult, list[list[str]]]:
    log = pytester.path / "servex.log"
    pytester.makeconftest(INNER_CONFTEST)
    pytester.makepyfile(test_inner=INNER_TESTS)
    monkeypatch.setenv("SERVEX_TEST_LOG", str(log))
    result = pytester.runpytest_subprocess(*args, timeout=600)
    lines = log.read_text().splitlines() if log.exists() else []
    return result, [line.split() for line in lines]


def _assert_each_worker_has_its_own_prepared_database(
    lines: list[list[str]], workers: set[str]
) -> None:
    tests = [line for line in lines if line[0] == "test"]
    assert {line[1] for line in tests} == workers
    # prepare ran once on each worker database: MySQL has no template to copy.
    assert sorted(line[1] for line in lines if line[0] == "prepare") == sorted(workers)
    for worker in workers:
        counts = sorted(int(line[2]) for line in tests if line[1] == worker)
        assert counts == list(range(len(counts)))  # it sees only its own rows
    assert len({line[3] for line in tests}) == 1  # one server
    assert {line[5] for line in tests} == {"000"}  # no binary log, no sync, no flush


@pytest.fixture(params=IMAGES)
def image(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> str:
    pytest.importorskip("pymysql")
    monkeypatch.setenv("SERVEX_MYSQL_IMAGE", request.param)
    monkeypatch.delenv("SERVEX_MYSQL_URL", raising=False)
    return str(request.param)


@needs_docker
def test_serial_run_uses_one_database(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, image: str
) -> None:
    before = _servex_containers()
    result, lines = _run(pytester, monkeypatch, "-p", "no:parallex", "-p", "no:xdist")
    result.assert_outcomes(passed=4)
    _assert_each_worker_has_its_own_prepared_database(lines, {"servex_main"})
    assert {line[4] for line in lines if line[0] == "test"} == {image.partition(":")[0]}
    assert not _servex_containers() - before  # removed at session end


@needs_docker
def test_parallex_workers_share_one_server(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, image: str
) -> None:
    before = _servex_containers()
    result, lines = _run(pytester, monkeypatch, "--parallel=fork", "--parallel-workers=2")
    result.assert_outcomes(passed=4)
    # PARALLEX_MAX_WORKERS=1 on a small machine gives one worker, not two.
    workers = {line[1] for line in lines if line[0] == "test"}
    assert workers and workers <= {"servex_f0", "servex_f1"}
    _assert_each_worker_has_its_own_prepared_database(lines, workers)
    assert not _servex_containers() - before


@needs_docker
def test_xdist_workers_share_one_server(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, image: str
) -> None:
    before = _servex_containers()
    result, lines = _run(pytester, monkeypatch, "-p", "no:parallex", "-n", "2")
    result.assert_outcomes(passed=4)
    _assert_each_worker_has_its_own_prepared_database(lines, {"servex_gw0", "servex_gw1"})
    assert not _servex_containers() - before  # the controller removed the one container


@needs_docker
def test_clean_fixture_prepares_the_database_again_before_each_test(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, image: str
) -> None:
    log = pytester.path / "servex.log"
    pytester.makeconftest(INNER_CONFTEST)
    pytester.makepyfile(test_inner=INNER_CLEAN)
    monkeypatch.setenv("SERVEX_TEST_LOG", str(log))
    result = pytester.runpytest_subprocess("-p", "no:parallex", "-p", "no:xdist", timeout=600)
    result.assert_outcomes(passed=3)
    # Once for the worker database, then once before each of the two clean tests.
    assert log.read_text().splitlines() == ["prepare servex_main"] * 3


@needs_docker
def test_settings_fixture_reaches_the_server(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, image: str
) -> None:
    pytester.makeconftest(SETTINGS_CONFTEST)
    pytester.makepyfile(test_inner=INNER_SETTINGS)
    result = pytester.runpytest_subprocess("-p", "no:parallex", "-p", "no:xdist", timeout=600)
    result.assert_outcomes(passed=1)


@pytest.fixture
def external_server(monkeypatch: pytest.MonkeyPatch) -> Iterator[MysqlServer]:
    """A MariaDB container that the inner run gets as ``SERVEX_MYSQL_URL``."""
    pytest.importorskip("pymysql")
    with running(MARIADB, timeout=START_TIMEOUT) as started:
        server = MysqlServer(url=mysql.server_url(started.endpoint(mysql.PORT)))
        monkeypatch.setenv("SERVEX_MYSQL_URL", server.url)
        yield server


def _databases(server: MysqlServer) -> set[str]:
    with closing(mysql.connect(server.url)) as conn, conn.cursor() as cursor:
        cursor.execute("SHOW DATABASES")
        return {str(row[0]) for row in cursor.fetchall()}


@needs_docker
def test_url_variable_uses_that_server_and_starts_nothing(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, external_server: MysqlServer
) -> None:
    before = _servex_containers()
    mysql.create_empty(external_server, "servex_main")  # left by a killed run
    mysql.execute(external_server.database_url("servex_main"), "CREATE TABLE item (id int)")
    result, lines = _run(pytester, monkeypatch, "-p", "no:parallex", "-p", "no:xdist")
    result.assert_outcomes(passed=4)
    tests = [line for line in lines if line[0] == "test"]
    assert {line[3] for line in tests} == {external_server.url}
    assert not _servex_containers() - before
    assert "servex_main" not in _databases(external_server)  # dropped when the worker ended
