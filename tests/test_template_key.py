"""A keyed template database is kept between runs and built once (#26)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

from pytest_servex import POSTGRES, ServexError, postgres, running
from pytest_servex.postgres import PostgresServer
from tests.docker_available import needs_docker

# Import psycopg before the first pytester test. pytester puts sys.modules back after each
# test, and a psycopg first imported inside one is imported again by the next test, with
# new exception classes that ``except psycopg.OperationalError`` does not match.
pytest.importorskip("psycopg")


def test_keyed_template_name_joins_the_name_and_the_key() -> None:
    assert postgres.keyed_template_name("servex_template", "a1b2") == "servex_template_a1b2"


@pytest.mark.parametrize("key", ["", "A1", "a-b", "a b", "x" * 33, 'a"; DROP DATABASE x; --'])
def test_keyed_template_name_refuses_an_unsafe_key(key: str) -> None:
    with pytest.raises(ValueError, match="template key"):
        postgres.keyed_template_name("servex_template", key)


def test_keyed_template_name_refuses_a_name_longer_than_63_characters() -> None:
    with pytest.raises(ValueError, match="database name"):
        postgres.keyed_template_name("t" * 40, "k" * 32)


def test_hash_files_changes_with_content_names_and_new_files(tmp_path: Path) -> None:
    folder = tmp_path / "migrations"
    folder.mkdir()
    (folder / "0001.sql").write_text("CREATE TABLE a (x int);")
    first = postgres.hash_files([folder])
    assert len(first) == 16
    assert postgres.keyed_template_name("servex_template", first)  # a valid key
    assert postgres.hash_files([folder]) == first

    (folder / "0001.sql").write_text("CREATE TABLE a (x bigint);")
    changed = postgres.hash_files([folder])
    assert changed != first

    (folder / "0002.sql").write_text("")
    added = postgres.hash_files([folder])
    assert added != changed

    (folder / "0002.sql").rename(folder / "0003.sql")
    assert postgres.hash_files([folder]) != added


def test_hash_files_is_the_same_in_another_checkout(tmp_path: Path) -> None:
    for checkout in ("one", "two"):
        folder = tmp_path / checkout / "migrations" / "versions"
        folder.mkdir(parents=True)
        (folder / "0001.py").write_text("upgrade = 1")
        (tmp_path / checkout / "schema.sql").write_text("CREATE TABLE a (x int);")
    one, two = tmp_path / "one", tmp_path / "two"
    assert postgres.hash_files([one / "migrations", one / "schema.sql"]) == postgres.hash_files(
        [two / "migrations", two / "schema.sql"]
    )


def test_hash_files_skips_pycache(tmp_path: Path) -> None:
    folder = tmp_path / "migrations"
    folder.mkdir()
    (folder / "0001.py").write_text("upgrade = 1")
    before = postgres.hash_files([folder])
    (folder / "__pycache__").mkdir()
    (folder / "__pycache__" / "0001.cpython-312.pyc").write_bytes(b"\x00")
    assert postgres.hash_files([folder]) == before


def test_hash_files_names_a_missing_path(tmp_path: Path) -> None:
    with pytest.raises(ServexError, match="nothing_here"):
        postgres.hash_files([tmp_path / "nothing_here"])


# The inner suite. prepare writes one line per call and can be told to fail after it made
# a table. Each test writes its database and the template it is a copy of.
INNER_CONFTEST = """
import os
from pathlib import Path

import psycopg
import pytest

LOG = Path(os.environ["SERVEX_TEST_LOG"])


@pytest.fixture(scope="session")
def servex_postgres_template_key():
    return os.environ.get("SERVEX_TEST_KEY") or None


@pytest.fixture(scope="session")
def servex_postgres_prepare():
    def prepare(url):
        with LOG.open("a") as f:
            f.write("prepare\\n")
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute("CREATE TABLE item (id serial PRIMARY KEY, worker text)")
        if os.environ.get("SERVEX_TEST_FAIL"):
            raise RuntimeError("migration 0042 failed")
    return prepare
"""

INNER_TESTS = """
import os
from pathlib import Path

import psycopg
import pytest

LOG = Path(os.environ["SERVEX_TEST_LOG"])


@pytest.mark.parametrize("n", range(4))
def test_insert(servex_postgres, servex_postgres_template, n):
    with psycopg.connect(servex_postgres.url, autocommit=True) as conn:
        before = conn.execute("SELECT count(*) FROM item").fetchone()[0]
        conn.execute("INSERT INTO item (worker) VALUES (%s)", (servex_postgres.name,))
    with LOG.open("a") as f:
        f.write(f"test {servex_postgres.name} {before} {servex_postgres_template}\\n")
"""


@pytest.fixture
def long_lived_server(monkeypatch: pytest.MonkeyPatch) -> Iterator[PostgresServer]:
    """A Postgres container that outlives the inner runs, given to them as a URL."""
    with running(POSTGRES) as started:
        server = PostgresServer(url=postgres.admin_url(started.endpoint(postgres.PORT)))
        monkeypatch.setenv("SERVEX_POSTGRES_URL", server.url)
        yield server


def _run(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, *args: str
) -> tuple[pytest.RunResult, list[list[str]]]:
    """Run the inner suite once; return its result and the log lines of this run only."""
    log = pytester.path / "servex.log"
    log.unlink(missing_ok=True)
    pytester.makeconftest(INNER_CONFTEST)
    pytester.makepyfile(test_inner=INNER_TESTS)
    monkeypatch.setenv("SERVEX_TEST_LOG", str(log))
    result = pytester.runpytest_subprocess("-p", "no:parallex", *args, timeout=300)
    lines = log.read_text().splitlines() if log.exists() else []
    return result, [line.split() for line in lines]


SERIAL = ("-p", "no:xdist")


@needs_docker
def test_the_second_session_does_not_run_prepare(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, long_lived_server: PostgresServer
) -> None:
    monkeypatch.setenv("SERVEX_TEST_KEY", "k1")
    result, lines = _run(pytester, monkeypatch, *SERIAL)
    result.assert_outcomes(passed=4)
    assert lines.count(["prepare"]) == 1
    assert {line[3] for line in lines if line[0] == "test"} == {"servex_template_k1"}
    assert postgres.template_is_complete(long_lived_server, "servex_template_k1")

    result, lines = _run(pytester, monkeypatch, *SERIAL)
    result.assert_outcomes(passed=4)
    assert lines.count(["prepare"]) == 0
    # The table is there, and the rows of the first session are not: a copy of the template.
    assert sorted(int(line[2]) for line in lines if line[0] == "test") == [0, 1, 2, 3]

    monkeypatch.setenv("SERVEX_TEST_KEY", "k2")  # the migrations changed
    result, lines = _run(pytester, monkeypatch, *SERIAL)
    result.assert_outcomes(passed=4)
    assert lines.count(["prepare"]) == 1
    assert {line[3] for line in lines if line[0] == "test"} == {"servex_template_k2"}


@needs_docker
def test_a_template_whose_prepare_failed_is_built_again(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, long_lived_server: PostgresServer
) -> None:
    monkeypatch.setenv("SERVEX_TEST_KEY", "k1")
    monkeypatch.setenv("SERVEX_TEST_FAIL", "1")
    result, lines = _run(pytester, monkeypatch, *SERIAL)
    result.assert_outcomes(errors=4)
    result.stdout.fnmatch_lines(["*migration 0042 failed*"])
    assert lines == [["prepare"]]
    # The failed build left the database, with its table and with no comment.
    assert not postgres.template_is_complete(long_lived_server, "servex_template_k1")

    monkeypatch.delenv("SERVEX_TEST_FAIL")
    result, lines = _run(pytester, monkeypatch, *SERIAL)
    result.assert_outcomes(passed=4)  # CREATE TABLE passes: the old database was dropped
    assert lines.count(["prepare"]) == 1
    assert postgres.template_is_complete(long_lived_server, "servex_template_k1")


@needs_docker
def test_two_xdist_workers_build_the_keyed_template_once(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, long_lived_server: PostgresServer
) -> None:
    monkeypatch.setenv("SERVEX_TEST_KEY", "k1")
    result, lines = _run(pytester, monkeypatch, "-n", "2")
    result.assert_outcomes(passed=4)
    assert lines.count(["prepare"]) == 1
    tests = [line for line in lines if line[0] == "test"]
    assert {line[1] for line in tests} == {"servex_gw0", "servex_gw1"}
    assert {line[3] for line in tests} == {"servex_template_k1"}

    result, lines = _run(pytester, monkeypatch, "-n", "2")
    result.assert_outcomes(passed=4)
    assert lines.count(["prepare"]) == 0


@needs_docker
def test_parallex_workers_copy_the_keyed_template(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, long_lived_server: PostgresServer
) -> None:
    monkeypatch.setenv("SERVEX_TEST_KEY", "k1")
    for prepares in (1, 0):
        log = pytester.path / "servex.log"
        log.unlink(missing_ok=True)
        pytester.makeconftest(INNER_CONFTEST)
        pytester.makepyfile(test_inner=INNER_TESTS)
        monkeypatch.setenv("SERVEX_TEST_LOG", str(log))
        result = pytester.runpytest_subprocess(
            "--parallel=fork", "--parallel-workers=2", timeout=300
        )
        result.assert_outcomes(passed=4)
        lines = [line.split() for line in log.read_text().splitlines()]
        assert lines.count(["prepare"]) == prepares
        assert {line[3] for line in lines if line[0] == "test"} == {"servex_template_k1"}


@needs_docker
def test_without_a_key_every_session_runs_prepare(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, long_lived_server: PostgresServer
) -> None:
    monkeypatch.delenv("SERVEX_TEST_KEY", raising=False)
    for _ in range(2):
        result, lines = _run(pytester, monkeypatch, *SERIAL)
        result.assert_outcomes(passed=4)
        assert lines.count(["prepare"]) == 1
        assert {line[3] for line in lines if line[0] == "test"} == {"servex_template"}


@needs_docker
def test_two_sessions_at_once_build_the_template_once(long_lived_server: PostgresServer) -> None:
    import threading

    calls: list[str] = []
    inside = threading.Event()
    release = threading.Event()

    def slow_prepare(url: str) -> None:
        calls.append(url)
        inside.set()
        release.wait(timeout=30)

    built: list[bool] = []

    def session() -> None:
        built.append(
            postgres.ensure_template(long_lived_server, "servex_template_k1", slow_prepare)
        )

    first = threading.Thread(target=session)
    second = threading.Thread(target=session)
    first.start()
    assert inside.wait(timeout=30)
    second.start()
    second.join(timeout=1)
    assert second.is_alive()  # it waits for the advisory lock of the first
    release.set()
    first.join(timeout=30)
    second.join(timeout=30)
    assert sorted(built) == [False, True]
    assert len(calls) == 1
