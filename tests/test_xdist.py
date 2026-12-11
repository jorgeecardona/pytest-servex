"""One server and one template for all pytest-xdist workers (#19)."""

from __future__ import annotations

import json
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from pytest_servex import DockerUnavailable, ServexError, lifecycle
from pytest_servex._engine import Engine
from pytest_servex._shared import WORKERINPUT_KEY, SharedRun, lock_timeout_from_env, locked, once
from tests.docker_available import needs_docker


def _run_in(directory: Path) -> SharedRun:
    return SharedRun(directory=directory, run_id="run1", owner_pid=1)


def test_once_builds_one_time_and_the_next_caller_reads_the_result(tmp_path: Path) -> None:
    calls: list[str] = []

    def build() -> str:
        calls.append("build")
        return "postgresql://host:5432/postgres"

    run = _run_in(tmp_path)
    assert once(run, "server", build) == "postgresql://host:5432/postgres"
    assert once(run, "server", build) == "postgresql://host:5432/postgres"
    assert calls == ["build"]
    assert once(run, "other", lambda: "second") == "second"  # one result per name


def test_once_gives_a_failed_build_to_the_next_caller_without_building_again(
    tmp_path: Path,
) -> None:
    calls: list[str] = []

    def build() -> str:
        calls.append("build")
        raise RuntimeError("migration 0042 failed")

    run = _run_in(tmp_path)
    with pytest.raises(RuntimeError, match="migration 0042 failed"):
        once(run, "template", build)
    with pytest.raises(ServexError, match="RuntimeError: migration 0042 failed"):
        once(run, "template", build)
    assert calls == ["build"]


def test_once_does_not_save_docker_unavailable(tmp_path: Path) -> None:
    def no_docker() -> str:
        raise DockerUnavailable("no socket")

    run = _run_in(tmp_path)
    # Each worker must raise DockerUnavailable itself: SERVEX_MISSING=skip looks for that class.
    with pytest.raises(DockerUnavailable):
        once(run, "server", no_docker)
    with pytest.raises(DockerUnavailable):
        once(run, "server", no_docker)
    assert once(run, "server", lambda: "url") == "url"


def test_a_held_lock_raises_a_clear_error_after_the_timeout(tmp_path: Path) -> None:
    run = _run_in(tmp_path)
    with (
        locked(tmp_path / "server.lock", timeout=1),
        pytest.raises(ServexError, match="SERVEX_LOCK_TIMEOUT"),
    ):
        once(run, "server", lambda: "url", timeout=0.2)
    assert once(run, "server", lambda: "url", timeout=0.2) == "url"  # free after the block


HOLD_THE_LOCK = """
import sys
import time
from pathlib import Path

from pytest_servex._shared import locked

with locked(Path(sys.argv[1]), timeout=5):
    print("held", flush=True)
    time.sleep(120)
"""


@pytest.mark.skipif(sys.platform == "win32", reason="kills a process with SIGKILL")
def test_the_lock_of_a_killed_process_is_free_at_once(tmp_path: Path) -> None:
    holder = subprocess.Popen(  # noqa: S603  # this interpreter, a fixed script
        [sys.executable, "-c", HOLD_THE_LOCK, str(tmp_path / "server.lock")],
        stdout=subprocess.PIPE,
        text=True,
    )
    try:
        assert holder.stdout is not None
        assert holder.stdout.readline().strip() == "held"
        with pytest.raises(ServexError):
            once(_run_in(tmp_path), "server", lambda: "url", timeout=0.2)
        holder.kill()
        holder.wait(timeout=10)
        assert once(_run_in(tmp_path), "server", lambda: "url", timeout=2) == "url"
    finally:
        holder.kill()
        holder.wait(timeout=10)


def test_shared_run_survives_the_trip_through_workerinput(tmp_path: Path) -> None:
    run = SharedRun(directory=tmp_path, run_id="abc", owner_pid=4242)
    sent = json.loads(json.dumps({WORKERINPUT_KEY: run.as_workerinput()}))  # plain values only
    assert SharedRun.from_workerinput(sent) == run
    assert SharedRun.from_workerinput({"workerid": "gw0"}) is None


def test_lock_timeout_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SERVEX_LOCK_TIMEOUT", raising=False)
    assert lock_timeout_from_env() == 600
    monkeypatch.setenv("SERVEX_LOCK_TIMEOUT", "30m")
    assert lock_timeout_from_env() == 1800
    monkeypatch.setenv("SERVEX_LOCK_TIMEOUT", "soon")
    with pytest.raises(ServexError, match="SERVEX_LOCK_TIMEOUT"):
        lock_timeout_from_env()


def test_shared_labels_carry_the_controller_pid_and_the_run() -> None:
    labels = lifecycle.shared_labels("abc", 4242)
    assert labels[lifecycle.LABEL_PID] == "4242"
    assert labels[lifecycle.LABEL_RUN] == "abc"
    assert labels[lifecycle.LABEL_HOST] == lifecycle.run_labels()[lifecycle.LABEL_HOST]


# The inner suite. prepare writes one line per call. Each test writes one line: its
# database, the rows it found there, the server URL, how many containers carry the run's
# label at that moment, and the run id.
INNER_CONFTEST = """
import os
import signal
from pathlib import Path

import psycopg
import pytest

LOG = Path(os.environ["SERVEX_TEST_LOG"])
KILL_ONCE = os.environ.get("SERVEX_TEST_KILL_ONCE")


@pytest.fixture(scope="session")
def servex_postgres_prepare():
    def prepare(url):
        with LOG.open("a") as f:
            f.write("prepare\\n")
        if KILL_ONCE and not Path(KILL_ONCE).exists():
            Path(KILL_ONCE).write_text("killed")
            os.kill(os.getpid(), signal.SIGKILL)
        with psycopg.connect(url, autocommit=True) as conn:
            conn.execute("CREATE TABLE item (id serial PRIMARY KEY, worker text)")
    return prepare
"""

INNER_COMMON = """
import json
import os
from pathlib import Path

import psycopg
import pytest

from pytest_servex import lifecycle, valkey
from pytest_servex._engine import Engine

LOG = Path(os.environ["SERVEX_TEST_LOG"])
RUN = os.environ["PYTEST_XDIST_TESTRUNUID"]


def containers_of_this_run():
    filters = json.dumps({"label": [f"{lifecycle.LABEL_RUN}={RUN}"]})
    with Engine() as engine:
        return len(engine.call("GET", "/containers/json", query={"all": "1", "filters": filters}))


def insert(database):
    with psycopg.connect(database.url, autocommit=True) as conn:
        before = conn.execute("SELECT count(*) FROM item").fetchone()[0]
        conn.execute("INSERT INTO item (worker) VALUES (%s)", (database.name,))
    return before
"""

INNER_POSTGRES = (
    INNER_COMMON
    + """

@pytest.mark.parametrize("n", range(6))
def test_insert(servex_postgres, servex_postgres_server, n):
    before = insert(servex_postgres)
    with LOG.open("a") as f:
        f.write(
            f"test {servex_postgres.name} {before} {servex_postgres_server.url} "
            f"{containers_of_this_run()} {RUN}\\n"
        )
"""
)

INNER_POSTGRES_AND_VALKEY = (
    INNER_COMMON
    + """

@pytest.mark.parametrize("n", range(4))
def test_insert(servex_postgres, servex_postgres_server, servex_valkey, servex_valkey_server, n):
    before = insert(servex_postgres)
    (hits,) = valkey.command(servex_valkey.url, ("INCR", "hits"))
    with LOG.open("a") as f:
        f.write(
            f"test {servex_postgres.name} {before} {servex_postgres_server.url} "
            f"{containers_of_this_run()} {RUN}\\n"
        )
        f.write(f"valkey {servex_valkey.index} {hits} {servex_valkey_server.url}\\n")
"""
)


def _containers_of(run_id: str) -> int:
    filters = json.dumps({"label": [f"{lifecycle.LABEL_RUN}={run_id}"]})
    with Engine() as engine:
        found: list[Any] = engine.call(
            "GET", "/containers/json", query={"all": "1", "filters": filters}
        )
    return len(found)


def _run(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, tests: str, workers: int
) -> tuple[pytest.RunResult, list[list[str]]]:
    log = pytester.path / "servex.log"
    pytester.makeconftest(INNER_CONFTEST)
    pytester.makepyfile(test_inner=tests)
    monkeypatch.setenv("SERVEX_TEST_LOG", str(log))
    result = pytester.runpytest_subprocess("-p", "no:parallex", "-n", str(workers), timeout=300)
    return result, [line.split() for line in log.read_text().splitlines()]


def _assert_each_worker_started_from_the_template(tests: list[list[str]]) -> None:
    for worker in {line[1] for line in tests}:
        counts = sorted(int(line[2]) for line in tests if line[1] == worker)
        assert counts == list(range(len(counts)))


@needs_docker
def test_two_workers_share_one_postgres_and_one_valkey(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    result, lines = _run(pytester, monkeypatch, INNER_POSTGRES_AND_VALKEY, workers=2)
    result.assert_outcomes(passed=4)
    assert lines.count(["prepare"]) == 1  # the template is built by one worker
    tests = [line for line in lines if line[0] == "test"]
    assert {line[1] for line in tests} == {"servex_gw0", "servex_gw1"}
    _assert_each_worker_started_from_the_template(tests)
    assert len({line[3] for line in tests}) == 1  # one Postgres URL
    assert {line[4] for line in tests} == {"2"}  # one Postgres and one Valkey container
    cache = [line for line in lines if line[0] == "valkey"]
    assert {line[1] for line in cache} == {"0", "1"}  # a database number per worker
    assert sorted(line[2] for line in cache) == [":1", ":1", ":2", ":2"]  # each counts alone
    assert len({line[3] for line in cache}) == 1  # one Valkey URL
    (run_id,) = {line[5] for line in tests}
    assert _containers_of(run_id) == 0  # the controller removed both


@needs_docker
def test_three_workers_share_one_postgres(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    result, lines = _run(pytester, monkeypatch, INNER_POSTGRES, workers=3)
    result.assert_outcomes(passed=6)
    assert lines.count(["prepare"]) == 1
    tests = [line for line in lines if line[0] == "test"]
    assert {line[1] for line in tests} == {"servex_gw0", "servex_gw1", "servex_gw2"}
    _assert_each_worker_started_from_the_template(tests)
    assert len({line[3] for line in tests}) == 1
    assert {line[4] for line in tests} == {"1"}  # one container for three workers
    (run_id,) = {line[5] for line in tests}
    assert _containers_of(run_id) == 0


@needs_docker
@pytest.mark.skipif(sys.platform == "win32", reason="kills a worker with SIGKILL")
def test_a_worker_killed_while_it_builds_the_template_does_not_block_the_others(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The first worker in prepare kills itself there: it holds the template lock and has
    # written no result. xdist fails that one test and starts a new worker.
    monkeypatch.setenv("SERVEX_TEST_KILL_ONCE", str(pytester.path / "killed"))
    result, lines = _run(pytester, monkeypatch, INNER_POSTGRES, workers=2)
    result.assert_outcomes(passed=5, failed=1)
    result.stdout.fnmatch_lines(["*crashed while running*"])
    assert lines.count(["prepare"]) == 2  # the killed build, then one full build
    tests = [line for line in lines if line[0] == "test"]
    _assert_each_worker_started_from_the_template(tests)
    assert len({line[3] for line in tests}) == 1  # the server of the killed worker is kept
    assert {line[4] for line in tests} == {"1"}
    (run_id,) = {line[5] for line in tests}
    assert _containers_of(run_id) == 0


INNER_SLEEPS = """
import os
import time
from pathlib import Path


def test_waits_for_the_signal(servex_valkey):
    Path(os.environ["SERVEX_TEST_RUN_FILE"]).write_text(os.environ["PYTEST_XDIST_TESTRUNUID"])
    time.sleep(120)
"""


@needs_docker
@pytest.mark.skipif(sys.platform == "win32", reason="sends SIGTERM")
def test_sigterm_to_the_controller_removes_the_shared_container(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    run_file = pytester.path / "run_id"
    pytester.makepyfile(test_inner=INNER_SLEEPS)
    monkeypatch.setenv("SERVEX_TEST_RUN_FILE", str(run_file))
    args = [sys.executable, "-m", "pytest", "-p", "no:parallex", "-p", "no:cacheprovider", "-n2"]
    process = subprocess.Popen(  # noqa: S603  # this interpreter, fixed arguments
        args, cwd=pytester.path, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
    )
    try:
        deadline = time.monotonic() + 60
        while not (run_file.exists() and run_file.read_text()):
            assert process.poll() is None, "the inner run ended before the test started"
            assert time.monotonic() < deadline, "the inner test did not start"
            time.sleep(0.1)
        run_id = run_file.read_text()
        assert _containers_of(run_id) == 1  # it runs before the signal
        process.send_signal(signal.SIGTERM)
        output, _ = process.communicate(timeout=90)
    finally:
        process.kill()
    assert process.returncode == 143, output
    assert _containers_of(run_id) == 0
