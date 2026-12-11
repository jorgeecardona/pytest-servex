"""SIGTERM stops the run through pytest, so fixture teardown removes the containers (#24)."""

from __future__ import annotations

import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from pytest_servex._engine import Engine
from tests.docker_available import needs_docker

INNER_SLEEPS = """
import os
import time
from pathlib import Path

from pytest_servex import Container, container_fixture

box = container_fixture(Container(image="alpine:3", command=("sleep", "300")))


def test_waits_for_the_signal(box):
    Path(os.environ["SERVEX_TEST_ID_FILE"]).write_text(box.id)
    time.sleep(120)
"""


def _wait_for_text(path: Path, process: subprocess.Popen[str], timeout: float) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if path.exists() and (text := path.read_text()):
            return text
        if process.poll() is not None:
            break
        time.sleep(0.1)
    pytest.fail(f"the inner run wrote no container id (exit code {process.poll()})")


@needs_docker
def test_sigterm_removes_the_container(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    id_file = pytester.path / "container_id"
    pytester.makepyfile(test_inner=INNER_SLEEPS)
    monkeypatch.setenv("SERVEX_TEST_ID_FILE", str(id_file))
    process = subprocess.Popen(
        [sys.executable, "-m", "pytest", "-p", "no:parallex", "-p", "no:cacheprovider"],
        cwd=pytester.path,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        container = _wait_for_text(id_file, process, timeout=60)
        with Engine() as engine:
            engine.call("GET", f"/containers/{container}/json")  # it runs before the signal
        process.send_signal(signal.SIGTERM)
        output, _ = process.communicate(timeout=60)
    finally:
        process.kill()
    assert process.returncode == 143, output
    assert "SIGTERM" in output
    with Engine() as engine, pytest.raises(LookupError):
        engine.call("GET", f"/containers/{container}/json")


INNER_OWN_HANDLER_CONFTEST = """
import signal


def own_handler(signum, frame):
    raise SystemExit(7)


signal.signal(signal.SIGTERM, own_handler)
"""

INNER_OWN_HANDLER = """
import signal

import conftest


def test_handler_is_not_replaced():
    assert signal.getsignal(signal.SIGTERM) is conftest.own_handler
"""


def test_a_handler_that_is_not_the_default_is_kept(pytester: pytest.Pytester) -> None:
    pytester.makeconftest(INNER_OWN_HANDLER_CONFTEST)
    pytester.makepyfile(test_inner=INNER_OWN_HANDLER)
    pytester.runpytest_subprocess("-p", "no:parallex").assert_outcomes(passed=1)


INNER_INSTALLED = """
import signal

from pytest_servex import plugin


def test_handler_is_installed_during_the_run():
    assert signal.getsignal(signal.SIGTERM) is plugin._exit_on_sigterm
"""

MAIN_SCRIPT = """
import signal
import sys

import pytest

assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL
code = pytest.main(["-p", "no:parallex", "-p", "no:cacheprovider", "test_inner.py"])
assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL, "handler not restored"
sys.exit(code)
"""

THREAD_SCRIPT = """
import signal
import sys
import threading

import pytest

codes = []
args = ["-p", "no:parallex", "-p", "no:cacheprovider", "-k", "not installed", "test_inner.py"]
thread = threading.Thread(target=lambda: codes.append(pytest.main(args)))
thread.start()
thread.join()
assert signal.getsignal(signal.SIGTERM) is signal.SIG_DFL
# Exit code 5: the one test is deselected. The run itself must not fail off the main thread.
sys.exit(0 if codes == [pytest.ExitCode.NO_TESTS_COLLECTED] else 1)
"""


def test_default_handler_is_restored_at_session_end(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(test_inner=INNER_INSTALLED, main_script=MAIN_SCRIPT)
    result = pytester.run(sys.executable, "main_script.py")
    assert result.ret == 0, result.stdout.str() + result.stderr.str()
    result.assert_outcomes(passed=1)


def test_nothing_is_installed_off_the_main_thread(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(test_inner=INNER_INSTALLED, thread_script=THREAD_SCRIPT)
    result = pytester.run(sys.executable, "thread_script.py")
    assert result.ret == 0, result.stdout.str() + result.stderr.str()
