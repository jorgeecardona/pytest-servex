"""The plugin loads in every pytest run, so loading must not warn and must not need a libpq.

Each test runs an inner pytest in a subprocess. No Docker is needed.
"""

from __future__ import annotations

import pytest

# Loaded with ``-p``, so before the entry-point plugins: ``import psycopg`` then raises
# ImportError, as it does when no libpq is installed.
BLOCK_PSYCOPG = """
import sys

sys.modules["psycopg"] = None
"""

INNER_WORKER_ID = """
def test_worker_id(worker_id):
    assert worker_id == "main"
"""

INNER_NO_POSTGRES = """
import pytest_servex


def test_plugin_is_loaded(pytestconfig):
    assert pytestconfig.pluginmanager.hasplugin("servex")
    assert pytest_servex.VALKEY.image
"""

INNER_POSTGRES = """
def test_database(servex_postgres):
    pass
"""


def test_serial_run_passes_with_warnings_as_errors(pytester: pytest.Pytester) -> None:
    # pytest 9 warns about a session fixture defined as an instance method (#12).
    pytester.makepyfile(test_inner=INNER_WORKER_ID)
    result = pytester.runpytest_subprocess("-p", "no:parallex", "-p", "no:xdist", "-W", "error")
    result.assert_outcomes(passed=1)


def test_plugin_loads_without_psycopg(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(block_psycopg=BLOCK_PSYCOPG, test_inner=INNER_NO_POSTGRES)
    result = pytester.runpytest_subprocess("-p", "block_psycopg", "-p", "no:parallex")
    result.assert_outcomes(passed=1)  # (#12)


def test_postgres_fixture_without_psycopg_names_the_package(pytester: pytest.Pytester) -> None:
    pytester.makepyfile(block_psycopg=BLOCK_PSYCOPG, test_inner=INNER_POSTGRES)
    result = pytester.runpytest_subprocess("-p", "block_psycopg", "-p", "no:parallex")
    result.assert_outcomes(errors=1)
    output = result.stdout.str()
    assert "ServexError" in output
    assert "psycopg[binary]" in output
