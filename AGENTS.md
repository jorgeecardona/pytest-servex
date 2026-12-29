# AGENTS.md

Guidance for AI coding agents working in this repo. Humans: read README.md and CHANGELOG.md.

## Overview

pytest-servex: a pytest plugin that starts the Docker containers your tests need, with one
database per worker.
Under pytest-parallex one container serves the whole run. Under pytest-xdist the Postgres, MySQL
and Valkey servers and the Postgres template are shared too: one worker builds each under a file
lock (`_shared.py`), and the controller removes the containers. A `container_fixture` container still
starts once per xdist worker.

## Build

- `uv sync` installs dependencies. Toolchain (moon, uv) is pinned in `.prototools`;
  `proto install` brings it up.
- `make install-hooks` once, to enable the tracked git hooks.

## Test

- `make test` runs the suite.
- `make check` runs lint + format-check + typecheck + prose + test. CI runs the same tasks and more via
  `moon run :ci`.
- Everything in `make check` must pass before you commit.
- `make prose` checks docs, comments and docstrings with `grice`. Rewrite a flagged sentence and
  keep every fact. Do not swap a word or a dash only to pass, and do not add findings to
  `grice-baseline.txt`.

## Style

- Format and autofix: `make format` (ruff, line length 100).
- Lint: `make lint`. Types: `make typecheck` (pyright strict on `src/` and `tests/`).
- Prefer frozen dataclasses and explicit types. Keep the public API typed (`py.typed`).

## Design rules

Jorge, 2026-11-16: the Zen of Python is the guide.

- Frozen dataclasses for every spec (`Network`, `Volume`, `Tmpfs`, `Mount`, `Bind`, `Container`)
  and every result (`RunningContainer`). Change one with `dataclasses.replace`, never by mutation.
- Plain verbs: `start()`, `stop()`, and the context manager `running()`. No builder chains
  (`.with_env().with_port()`), no class per service. A service is data: `POSTGRES = Container(...)`.
- Flat, explicit flow: `with running(net), running(pg) as started:`.
- Results hold ids and endpoints only, never a live Docker client.

## Gotchas

- Most tests need a Docker daemon. They skip themselves without one (`tests/docker_available.py`).
- `tests/test_dind.py` runs only with a `tcp://` `DOCKER_HOST`: the CI jobs `dind-tls` and
  `dind-plain` (a `docker:dind` service). `tests/test_tls.py` needs no Docker: it uses a local
  server and certificates made with the `openssl` command.
- `tests/test_flows.py` model-checks start, stop, crash and cleanup order with musil. Change it
  when the lifecycle order changes.
- `tests/test_mysql.py` needs PyMySQL (dev group) and pulls `mysql:8.4` (800 MB) and
  `mariadb:11.4`. PyMySQL is an optional extra (`mysql`): import it inside functions only.
- Never keep a Docker client in a fixture value or module global. Under pytest-parallex the
  controller forks workers, and a shared client socket breaks. Open and close one per call
  (see `_engine.py`, which uses stdlib `http.client`; do not add the docker SDK).
- Fixtures that must run once per worker request `worker_id`. That is how parallex knows not
  to build them in the controller.
- Version lives as `__version__` in `src/pytest_servex/__init__.py`; `pyproject.toml` reads it
  via `[tool.hatch.version]` (`version` is `dynamic`). The pre-commit hook auto-bumps it when
  `src/` changes. Do not edit versions by hand elsewhere.
- With pytest-xdist installed and no `-n`, `worker_id` is xdist's `master`. A test that asserts
  `servex_main` passes `-p no:xdist` to its inner run.
- Record follow-ups in `docs/issues/`, not as scattered TODO comments.
