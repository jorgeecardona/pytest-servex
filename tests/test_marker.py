"""The ``servex`` marker and ``SERVEX_MISSING=skip`` (#21).

Each test runs an inner pytest in a subprocess. No Docker is needed: the marker tests only
collect, and the others point ``DOCKER_HOST`` at a socket that does not exist.
"""

from __future__ import annotations

import pytest

INNER = """
import pytest
from pytest_servex import Container, container_fixture

box = container_fixture(Container(image="alpine:3", command=("sleep", "300")))


@pytest.fixture
def cache(servex_valkey):
    return servex_valkey


def test_plain():
    pass


def test_builtin(servex_valkey):
    pass


def test_builtin_again(servex_valkey_clean):
    pass


def test_through_a_fixture(cache):
    pass


def test_generic(box):
    pass


def test_generic_again(box):
    pass
"""

MISSING_SOCKET = "unix:///nonexistent/servex-test/docker.sock"


def _collected(pytester: pytest.Pytester, *args: str) -> set[str]:
    pytester.makepyfile(test_inner=INNER)
    result = pytester.runpytest_subprocess(
        "-p", "no:parallex", "--collect-only", "-q", "--strict-markers", *args
    )
    assert result.ret == 0
    return {line.split("::")[1] for line in result.outlines if "::" in line}


def test_marker_selects_the_tests_that_use_a_servex_fixture(pytester: pytest.Pytester) -> None:
    assert _collected(pytester, "-m", "servex") == {
        "test_builtin",
        "test_builtin_again",
        "test_through_a_fixture",
        "test_generic",
        "test_generic_again",
    }


def test_not_servex_leaves_the_tests_that_need_no_container(pytester: pytest.Pytester) -> None:
    assert _collected(pytester, "-m", "not servex") == {"test_plain"}


def test_marker_is_registered(pytester: pytest.Pytester) -> None:
    result = pytester.runpytest_subprocess("-p", "no:parallex", "--markers")
    result.stdout.fnmatch_lines(["@pytest.mark.servex:*"])


def _run_without_docker(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch, *args: str
) -> pytest.RunResult:
    monkeypatch.setenv("DOCKER_HOST", MISSING_SOCKET)
    monkeypatch.delenv("SERVEX_VALKEY_URL", raising=False)
    pytester.makepyfile(test_inner=INNER)
    return pytester.runpytest_subprocess("-rs", *args)


def test_missing_docker_is_an_error_by_default(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SERVEX_MISSING", raising=False)
    result = _run_without_docker(pytester, monkeypatch, "-p", "no:parallex")
    result.assert_outcomes(passed=1, errors=5)
    result.stdout.fnmatch_lines(["*DockerUnavailable*"])


def test_missing_docker_is_a_skip_with_the_variable(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SERVEX_MISSING", "skip")
    result = _run_without_docker(pytester, monkeypatch, "-p", "no:parallex")
    # The second test of each session fixture is skipped too, not an error.
    result.assert_outcomes(passed=1, skipped=5)
    result.stdout.fnmatch_lines(["*Docker is not available: cannot reach the Docker API*"])


def test_missing_docker_is_a_skip_with_the_option(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("SERVEX_MISSING", raising=False)
    result = _run_without_docker(
        pytester, monkeypatch, "-p", "no:parallex", "--servex-missing=skip"
    )
    result.assert_outcomes(passed=1, skipped=5)


def test_missing_docker_is_a_skip_under_parallex(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    # parallex builds session fixtures in the controller, outside any test. A skip raised
    # there would stop the run, so the error must reach a test setup first.
    monkeypatch.setenv("SERVEX_MISSING", "skip")
    result = _run_without_docker(pytester, monkeypatch, "--parallel=fork", "--parallel-workers=2")
    result.assert_outcomes(passed=1, skipped=5)


def test_the_option_wins_over_the_variable(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SERVEX_MISSING", "skip")
    result = _run_without_docker(
        pytester, monkeypatch, "-p", "no:parallex", "--servex-missing=error"
    )
    result.assert_outcomes(passed=1, errors=5)


def test_an_unknown_policy_stops_the_run(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SERVEX_MISSING", "ignore")
    pytester.makepyfile(test_inner=INNER)
    result = pytester.runpytest_subprocess("-p", "no:parallex")
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*SERVEX_MISSING must be error or skip*"])


def test_a_bad_max_age_stops_the_run(
    pytester: pytest.Pytester, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("SERVEX_MAX_AGE", "2 hours")
    pytester.makepyfile(test_inner=INNER)
    result = pytester.runpytest_subprocess("-p", "no:parallex")
    assert result.ret == pytest.ExitCode.USAGE_ERROR
    result.stderr.fnmatch_lines(["*SERVEX_MAX_AGE is not a duration: '2 hours'*"])  # (#25)
