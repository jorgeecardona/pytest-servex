# Changelog

All notable changes to this project are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## [Unreleased]

### Added

- MySQL and MariaDB: `servex_mysql` gives each worker its own database on one server per run
  (`mysql:8.4` on tmpfs, durability off). Install `pytest-servex[mysql]`. Also
  `servex_mysql_clean`, `servex_mysql_prepare`, `servex_mysql_settings`, `servex_mysql_service`,
  `servex_mysql_server`, `SERVEX_MYSQL_URL` and `SERVEX_MYSQL_IMAGE` (`mariadb:11.4` works).
  MySQL has no template copy, so the prepare function runs once per worker database (#29).
- `servex_postgres_template_key` fixture: return a key and the template database is kept as
  `servex_template_<key>`. The next run on the same server (`SERVEX_POSTGRES_URL`) copies it
  and does not run the prepare function. `postgres.hash_files([Path("migrations")])` makes a
  key from file contents. A template whose prepare function failed is built again (#26).
- pytest-xdist: all workers share one Postgres container, one template and one Valkey
  container. The prepare function runs once per run, not once per worker. The controller
  removes the containers when the run ends. `SERVEX_LOCK_TIMEOUT` (default `10m`) sets how
  long a worker waits for another worker's build. A `container_fixture` container still
  starts once per worker (#19).
- `SERVEX_MAX_AGE=2h` makes every run also remove pytest-servex containers older than that,
  for a CI runner where every job has a new host name. Off by default (#25).
- `SERVEX_IMAGE_PREFIX=mirror.example/hub` pulls and starts every image with no registry host
  through that mirror, for example to stay under the Docker Hub pull limit in CI (#27).
- Ini option `servex_postgres_load = schema.sql seed.sql` runs SQL files on the template
  database, in order, with no `servex_postgres_prepare` override. An override still replaces
  it (#28).
- `servex_postgres_factory` fixture: `make("analytics")` gives this worker one more database,
  `servex_<worker>_analytics`, copied from the run's template or from the database named in
  `template=`. It is dropped when the worker ends. The fixtures
  `servex_postgres_template_name` and `servex_postgres_worker_prefix` change the database
  names (#22).
- `host`, `port`, `user` and `password` on `servex_postgres` and `servex_postgres_server`, read
  from the URL, for settings that take separate fields. The README has a Django recipe (#23).
- Marker `servex` on every test that uses a servex fixture, so `pytest -m "not servex"` runs
  the tests that need no container. `SERVEX_MISSING=skip` (or `--servex-missing=skip`) skips a
  test whose setup cannot reach Docker. The default is still an error (#21).
- `servex_valkey_clean` fixture: this worker's Valkey database, flushed before each test (#30).
- `servex_postgres_service` and `servex_valkey_service` fixtures return the container the
  server starts from. Override one in `conftest.py` to change the server without copying the
  server fixture (#18).
- `SERVEX_POSTGRES_ARGS` adds Postgres server flags after the default ones, for example
  `-c max_locks_per_transaction=256` (#17).
- `Network.unique("app")` and `Volume.unique("data")` give a name with a random suffix, so
  pytest-xdist workers and concurrent runs do not collide. The README example uses it (#9).

### Changed

- SIGTERM (a cancelled CI job, `kill`) now stops the run through pytest: fixture teardown
  removes the containers and the exit code is 143. The process used to end at once and leave
  them. Nothing changes when the program or another plugin has its own SIGTERM handler (#24).
- Python 3.14 and 3.15 are tested and supported.
- `servex_postgres` and every `servex_postgres_clean` reset copy the template with
  `STRATEGY = FILE_COPY` on Postgres 15 or newer. Older servers get the same statement as
  before. `postgres.clone(..., strategy="WAL_LOG")` asks for the Postgres default instead (#20).

### Fixed

- `start(Volume(name))` raises `Conflict` when the volume exists. It used to take the volume
  over, and `stop` then deleted it (#9).
- `servex_postgres_clean` now resets the database before every test. The first clean test after a
  `servex_postgres` test used to see that test's tables and rows (#5).
- `SERVEX_POSTGRES_IMAGE` works with Postgres 18 images whose tag does not start with `18`:
  `postgres:latest`, `postgres:alpine`, `pgvector/pgvector:pg18`, a digest. The container used
  to exit at start (#8).
- The cleanup of killed runs no longer removes the containers of a live run in another
  container with the same host name (for example two CI containers with `--network host` on one
  Docker socket). Objects now carry a pid namespace label. Objects left by a killed run of 0.4.6
  or older have no such label and are not removed: delete them with
  `docker rm -f $(docker ps -aq --filter label=pytest-servex)` (#11).
- Two sessions that clean up the same killed run at once (pytest-xdist workers) no longer fail
  when Docker answers that a container is being removed or that its network is still in use (#11).
- A serial run no longer prints `PytestRemovedIn10Warning` for the `worker_id` fixture, so it
  passes with `filterwarnings = error` (#12).
- pytest starts on a machine where psycopg has no libpq. Before, every pytest run in that
  environment failed at start, also in projects that use only Valkey. A Postgres fixture now
  raises a `ServexError` that names `psycopg[binary]` (#12).

## [0.4.3] - 2026-12-10

### Added

- A `tcp://` `DOCKER_HOST` can use TLS with a client certificate. Set `DOCKER_TLS_VERIFY=1` and
  `DOCKER_CERT_PATH`, as for the `docker` command. A GitLab CI job with the `docker:dind`
  service in its default TLS mode now works. The README has a CI example for the TLS mode and
  for the mode without TLS (#4).

## [0.4.2] - 2026-11-21

### Changed

- The PyPI summary and the README no longer say that one container serves all workers. Under
  pytest-xdist each worker starts its own container.
- The PyPI page lists Python 3.14 and no longer links to a documentation site that is not public.

## [0.4.1] - 2026-11-17

### Added

- `refresh(started)` returns the container with the ports Docker publishes now. Use it after a
  restart, which gives new host ports (#3).

### Changed

- The README says that the Postgres data directory is on tmpfs, so a restart starts a new empty
  database. Use `replace(POSTGRES, mounts=())` to keep data across a restart (#3).

## [0.4.0] - 2026-11-16

### Added

- `servex_postgres_clean`: a fresh copy of the template database before each test, seed rows
  included.

## [0.3.0] - 2026-11-16

### Added

- `Bind(source, target)` mounts a host path into a container, read-only by default (#1).
- `log_ready(pattern, times=1)` waits for a log line; `http_ready(port, path)` waits for an HTTP
  answer (#2).
- `logs(started)` returns a running container's output.

## [0.2.0] - 2026-11-16

### Added

- `servex_valkey`: a Valkey database number for each worker on one shared server. `REDIS` recipe
  and `SERVEX_VALKEY_IMAGE` for Redis.
- `container_fixture(Container(...))`: any image as a session fixture, started once per run.
- `SERVEX_VALKEY_URL` uses an existing Valkey or Redis server instead of starting a container.

## [0.1.3] - 2026-11-16

### Added

- `servex_postgres`: a Postgres database for each worker, copied from a template built once per run.
- `servex_postgres_prepare`: override it to run migrations or insert seed data into the template.
- `SERVEX_POSTGRES_URL` uses an existing server instead of starting a container.
- `SERVEX_POSTGRES_IMAGE` picks the Postgres image, including Postgres 18.
- Containers, networks and volumes left by a killed run are removed by the next run.
- `Network`, `Volume`, `Container` specs and `start`, `stop`, `running` to use containers outside
  pytest.
- `Container(pull=...)` with `missing`, `always`, `never`, plus `entrypoint`, `user`, `memory`,
  `shm_size` and `host_config`.
- Errors subclass built-ins: `NotReady` is a `TimeoutError`, `NotFound` a `LookupError`,
  `DockerUnavailable` a `ConnectionError`.
- A container that exits while starting fails at once with its logs, instead of waiting for the
  timeout.
- `SERVEX_HOST` sets where tests connect when the published ports are not on the `DOCKER_HOST`
  address.
- No docker SDK: the Docker API is called with the standard library.
