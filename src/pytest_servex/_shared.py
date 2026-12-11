"""Build one thing once for all pytest-xdist workers of a run: ``SharedRun``, ``once``.

The controller makes a ``SharedRun`` and sends it to each worker in ``workerinput``. A worker
calls ``once(run, name, build)``. The first caller runs ``build`` under a file lock and writes
the result to a JSON file in the run's directory. The other callers read that file (#19).

The lock is ``fcntl.flock`` (``msvcrt.locking`` on Windows), not the ``filelock`` package:
pytest-xdist does not install ``filelock``, and the operating system releases these locks
when the holder dies, so a killed worker leaves no stale lock.
"""

from __future__ import annotations

import contextlib
import json
import os
import sys
import time
from collections.abc import Callable, Generator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pytest_servex.errors import DockerUnavailable, ServexError
from pytest_servex.lifecycle import parse_duration

WORKERINPUT_KEY = "servex_shared_run"
ENV_LOCK_TIMEOUT = "SERVEX_LOCK_TIMEOUT"
LOCK_TIMEOUT = 600.0  # seconds; the holder may pull an image and run migrations
POLL = 0.05  # seconds between two tries to take the lock

if sys.platform == "win32":
    import msvcrt

    def _try_lock(fd: int) -> bool:
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError:
            return False
        return True

else:
    import fcntl

    def _try_lock(fd: int) -> bool:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return False
        return True


@dataclass(frozen=True)
class SharedRun:
    """What the pytest-xdist workers of one run share.

    Args:
        directory: Holds one lock file and one JSON result file per shared thing. The
            controller creates it and deletes it.
        run_id: xdist's ``testrunuid``. Shared containers carry it as a label.
        owner_pid: The controller's pid. Shared containers carry it, so they are stale
            only when the controller is dead.
    """

    directory: Path
    run_id: str
    owner_pid: int

    def as_workerinput(self) -> dict[str, str | int]:
        """Return the fields as plain values: execnet sends no ``Path`` and no dataclass."""
        return {
            "directory": str(self.directory),
            "run_id": self.run_id,
            "owner_pid": self.owner_pid,
        }

    @classmethod
    def from_workerinput(cls, workerinput: Mapping[str, Any]) -> SharedRun | None:
        """Return the run the controller sent, or None when it sent none."""
        sent: Mapping[str, Any] | None = workerinput.get(WORKERINPUT_KEY)
        if sent is None:
            return None
        return cls(
            directory=Path(str(sent["directory"])),
            run_id=str(sent["run_id"]),
            owner_pid=int(sent["owner_pid"]),
        )


def lock_timeout_from_env() -> float:
    """Return ``SERVEX_LOCK_TIMEOUT`` in seconds, or 600 when it is not set or empty.

    Raises:
        ServexError: The value is not a duration (see ``lifecycle.parse_duration``).
    """
    text = os.environ.get(ENV_LOCK_TIMEOUT, "").strip()
    if not text:
        return LOCK_TIMEOUT
    try:
        return parse_duration(text)
    except ServexError as err:
        raise ServexError(f"{ENV_LOCK_TIMEOUT} is {err}") from err


@contextlib.contextmanager
def locked(path: Path, timeout: float) -> Generator[None]:
    """Hold an exclusive lock on the file ``path`` for the block.

    The lock ends when the block ends, and also when the process dies.

    Raises:
        ServexError: Another process held the lock for ``timeout`` seconds.
    """
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        deadline = time.monotonic() + timeout
        while not _try_lock(fd):
            if time.monotonic() >= deadline:
                raise ServexError(
                    f"waited {timeout:g} s for the lock {path}: another pytest-xdist worker "
                    "holds it. It may be stuck while it starts a container or runs "
                    f"servex_postgres_prepare. Set {ENV_LOCK_TIMEOUT} to wait longer."
                )
            time.sleep(POLL)
        yield
    finally:
        os.close(fd)  # closing the file releases the lock


def _write(path: Path, content: Mapping[str, str]) -> None:
    # Write to another name and rename: a worker killed here leaves no half-written file.
    partial = path.with_suffix(f".{os.getpid()}.partial")
    partial.write_text(json.dumps(content))
    partial.replace(path)


def once(
    run: SharedRun, name: str, build: Callable[[], str], *, timeout: float | None = None
) -> str:
    """Return the result of ``build``, called by one worker only in the whole run.

    The first worker calls ``build`` under the lock ``<name>.lock`` and writes the result to
    ``<name>.json``. Each later worker waits for the lock and reads the file.

    - A worker killed inside ``build`` wrote no file, and its lock ends with it. The next
      worker calls ``build`` again.
    - An exception from ``build`` is written to the file. Each later worker raises
      ``ServexError`` with that message and does not call ``build``. ``DockerUnavailable``
      is the exception to this: it is not written, so each worker raises its own and
      ``SERVEX_MISSING=skip`` works in each of them.

    Args:
        run: The run the controller sent to this worker.
        name: Names the shared thing. Used in the file names.
        build: Makes the thing and returns the text every worker needs (a URL, a name).
        timeout: Seconds to wait for the lock. None reads ``SERVEX_LOCK_TIMEOUT``, and no
            variable means 600.

    Raises:
        ServexError: The lock was not free within ``timeout`` seconds, ``build`` failed in
            another worker, or ``SERVEX_LOCK_TIMEOUT`` is not a duration.
    """
    if timeout is None:
        timeout = lock_timeout_from_env()
    result = run.directory / f"{name}.json"
    with locked(run.directory / f"{name}.lock", timeout):
        if result.exists():
            saved: dict[str, str] = json.loads(result.read_text())
            if "error" in saved:
                raise ServexError(
                    f"another pytest-xdist worker failed to build {name}: {saved['error']}"
                )
            return saved["value"]
        try:
            value = build()
        except DockerUnavailable:
            raise
        except Exception as err:
            _write(result, {"error": f"{type(err).__name__}: {err}"})
            raise
        _write(result, {"value": value})
        return value
