<h1 align="center">pytest-servex</h1>

<p align="center"><strong>Start the Docker containers your tests need from a pytest fixture, with a separate database for each parallel worker.</strong></p>

<p align="center">
  <a href="https://pypi.org/project/pytest-servex/"><img alt="PyPI" src="https://img.shields.io/pypi/v/pytest-servex?style=flat-square"></a>
  <a href="https://pypi.org/project/pytest-servex/"><img alt="Python versions" src="https://img.shields.io/pypi/pyversions/pytest-servex?style=flat-square"></a>
  <a href="https://cardona-oss.gitlab.io/pytest-servex/"><img alt="Docs" src="https://img.shields.io/badge/docs-cardona--oss.gitlab.io%2Fpytest--servex-blue?style=flat-square"></a>
  <a href="https://gitlab.com/cardona-oss/pytest-servex/-/pipelines"><img alt="Pipeline" src="https://img.shields.io/gitlab/pipeline-status/cardona-oss%2Fpytest-servex?branch=main&style=flat-square"></a>
  <a href="https://gitlab.com/cardona-oss/pytest-servex/-/blob/main/LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-blue?style=flat-square"></a>
</p>

<p align="center">
  <a href="https://cardona-oss.gitlab.io/pytest-servex/">Docs</a> ·
  <a href="https://cardona-oss.gitlab.io/pytest-servex/api/">API reference</a> ·
  <a href="https://gitlab.com/cardona-oss/pytest-servex/-/blob/main/CHANGELOG.md">Changelog</a>
</p>

---

## Overview

Request `servex_postgres`, `servex_mysql` or `servex_valkey` in a test and get a database of
your own.
`container_fixture` turns any other image into a session fixture, and `running` starts one in
plain Python.

With [pytest-parallex](https://pypi.org/project/pytest-parallex/) the container starts once for
the whole run and each worker gets its own database on it. With pytest-xdist it is the same for
`servex_postgres`, `servex_mysql` and `servex_valkey`: one worker starts the container and the
others use it.

It is an alternative to
[testcontainers](https://gitlab.com/cardona-oss/pytest-servex/-/blob/main/README.md#why-pytest-servex).
It talks to the Docker API with the standard library: no docker SDK, no requests. Status: beta.

## Install

```bash
pip install pytest-servex "psycopg[binary]"
```

Requires Python 3.12+, pytest 8+ and a Docker daemon.

`psycopg` is the Postgres driver and a dependency of pytest-servex. It needs a libpq, and
`psycopg[binary]` brings one. Without a libpq the other fixtures still work, and a Postgres
fixture raises a `ServexError` that names `psycopg[binary]`.

The MySQL and MariaDB fixtures need PyMySQL, which is an extra:

```bash
pip install "pytest-servex[mysql]"
```

## Quickstart

Request `servex_postgres` in a test. It is this worker's own database:

```python
import psycopg


def test_insert(servex_postgres):
    with psycopg.connect(servex_postgres.url) as conn:
        conn.execute("CREATE TABLE t (x int)")
        conn.execute("INSERT INTO t VALUES (1)")
```

To run migrations once, override `servex_postgres_prepare` in `conftest.py`. Every worker
database starts as a copy of the result:

```python
import subprocess

import pytest


@pytest.fixture(scope="session")
def servex_postgres_prepare():
    def prepare(url: str) -> None:
        subprocess.run(["alembic", "upgrade", "head"], env={"DATABASE_URL": url}, check=True)

    return prepare
```

### Load SQL files

With a `schema.sql` you need no prepare function. Name the files in the pytest configuration,
for example in `pyproject.toml`:

```toml
[tool.pytest.ini_options]
servex_postgres_load = "sql/schema.sql sql/seed.sql"
```

- The files run on the template, in the order given, once per run.
- A relative path starts at the pytest rootdir.
- Each file runs in one transaction. A file that fails raises a `ServexError` that names it.
- The text goes to the server as it is. psql commands (`\connect`, `\copy`) and `COPY ... FROM
  stdin` data do not work: dump with `pg_dump --inserts`.
- An override of `servex_postgres_prepare` replaces the option. To run both, take the default
  as an argument and call it:

```python
import pytest


@pytest.fixture(scope="session")
def servex_postgres_prepare(servex_postgres_prepare):
    def prepare(url: str) -> None:
        servex_postgres_prepare(url)  # the SQL files
        ...  # then your own steps

    return prepare
```

### Keep the template between runs

On a Postgres server that outlives the run (`SERVEX_POSTGRES_URL`), the prepare function runs
at every pytest start. To run it only when the migrations change, override
`servex_postgres_template_key` in `conftest.py`:

```python
from pathlib import Path

import pytest

from pytest_servex import postgres


@pytest.fixture(scope="session")
def servex_postgres_template_key():
    return postgres.hash_files([Path("migrations"), Path("sql/seed.sql")])
```

- The template is named `servex_template_<key>`. A run that finds it complete copies it and
  does not call the prepare function.
- `postgres.hash_files` returns 16 hex characters from the content of the files. A folder
  counts every file below it. The key changes when a file changes, is added, is removed or is
  renamed.
- The key can be any string of `[a-z0-9_]`, 1 to 32 characters. It must cover everything the
  prepare function reads. A change the key does not cover is not applied.
- A template is complete when the prepare function returned with no error. Only then it gets
  the comment `pytest-servex: template complete` (`COMMENT ON DATABASE`). A template with no
  comment is dropped and built again.
- Two pytest sessions that start at the same time build it once. The second waits on a Postgres
  advisory lock.
- The template of an old key stays on the server. List them with `psql -l` and remove one with
  `DROP DATABASE servex_template_<key>`.
- With a container the key saves nothing: the container is new in every run.

### A clean database for every test

`servex_postgres` keeps rows from earlier tests on the same worker. Request
`servex_postgres_clean` instead to get a fresh copy of the template before each test, seed rows
included. The example uses SQLAlchemy (`pip install sqlalchemy`):

```python
from sqlalchemy import create_engine


def test_signup(servex_postgres_clean):
    engine = create_engine(servex_postgres_clean.sqlalchemy_url())
```

The reset drops the database and clones the template again. It closes open connections, so
create engines inside the test or use `pool_pre_ping=True`.

One measurement: 175 ms for a reset against 369 ms for one `TRUNCATE` of the same 66 tables
(`postgres:17-alpine`, a loaded machine, 2026-11-16).

### A second database

For an app with two databases (tenant, analytics, replica), request `servex_postgres_factory`.
It returns a function, `make(name, template=None)`:

```python
def test_report(servex_postgres, servex_postgres_factory):
    analytics = servex_postgres_factory("analytics")
    analytics.name  # servex_f0_analytics
    analytics.url
```

- The database is `servex_<worker>_<name>`. It is dropped when the worker ends.
- `template=None` copies the run's template, the one `servex_postgres_prepare` filled. So the
  database starts like `servex_postgres`.
- `template="other"` copies the database `other` on the same server. Create and fill it
  yourself, and close every connection to it first.
- A second call with the same name returns the same database and copies nothing.
- `name` takes `a-z`, `0-9` and `_`.

Two suites that share one server at the same time (`SERVEX_POSTGRES_URL`) need their own
database names. Override `servex_postgres_template_name` (default `servex_template`) and
`servex_postgres_worker_prefix` (default `servex`) in `conftest.py`:

```python
import pytest


@pytest.fixture(scope="session")
def servex_postgres_template_name():
    return "billing_template"


@pytest.fixture(scope="session")
def servex_postgres_worker_prefix():
    return "billing"  # billing_f0, billing_f0_analytics
```

### Host, port, user and password

`servex_postgres` and `servex_postgres_server` have a `url`. For settings that take separate
fields, both also have `host`, `port`, `user` and `password`, read from the URL and
percent-decoded. The example uses asyncpg (`pip install asyncpg`):

```python
import asyncpg


async def test_query(servex_postgres):
    conn = await asyncpg.connect(
        host=servex_postgres.host,
        port=servex_postgres.port,
        user=servex_postgres.user,
        password=servex_postgres.password,
        database=servex_postgres.name,
    )
```

### Django

With [pytest-django](https://pypi.org/project/pytest-django/), point `DATABASES` at
`servex_postgres_server`. Override `django_db_modify_db_settings` in `conftest.py`:

```python
import pytest


@pytest.fixture(scope="session")
def django_db_modify_db_settings(
    servex_postgres_server, django_db_modify_db_settings_parallel_suffix
):
    from django.conf import settings

    settings.DATABASES["default"].update(
        HOST=servex_postgres_server.host,
        PORT=servex_postgres_server.port,
        USER=servex_postgres_server.user,
        PASSWORD=servex_postgres_server.password,
    )
```

- pytest-django creates the test database and runs the migrations itself: `test_<NAME>`.
  Do not request `servex_postgres` here.
- Under pytest-xdist it creates one database per worker: `test_<NAME>_gw0`, `test_<NAME>_gw1`.
  Keep `django_db_modify_db_settings_parallel_suffix` in the arguments: it adds that suffix.
- Checked with Django 6.1, pytest-django 4.14 and pytest-xdist 3.8 (2026-12-11).

## Valkey and Redis

Request `servex_valkey`. Each worker gets its own database number, flushed when the worker
starts and ends. The example uses redis-py (`pip install redis`):

```python
import redis


def test_cache(servex_valkey):
    r = redis.Redis.from_url(servex_valkey.url)  # redis://127.0.0.1:32772/0
    r.set("k", "v")
```

`servex_valkey` keeps keys from earlier tests on the same worker. Request `servex_valkey_clean`
instead to get the same database flushed (`FLUSHDB`) before each test.

The container runs with persistence off and 128 databases. Set `SERVEX_VALKEY_IMAGE=redis:7-alpine`
to test against Redis instead.

## MySQL and MariaDB

Install the extra (`pip install "pytest-servex[mysql]"`), then request `servex_mysql`. It is this
worker's own database:

```python
from contextlib import closing

from pytest_servex import mysql


def test_insert(servex_mysql):
    # servex_mysql.url is mysql://root:servex@127.0.0.1:32773/servex_main
    with closing(mysql.connect(servex_mysql.url)) as conn, conn.cursor() as cursor:
        cursor.execute("CREATE TABLE t (x int)")
        cursor.execute("INSERT INTO t VALUES (1)")
```

- `mysql.connect(url)` returns a PyMySQL connection with autocommit on. For another driver, use
  `servex_mysql.host`, `.port`, `.user`, `.password` and `.name`, or
  `servex_mysql.sqlalchemy_url()` (`mysql+pymysql://...`).
- The default image is `mysql:8.4`. Set `SERVEX_MYSQL_IMAGE=mariadb:11.4` to test against
  MariaDB. Both are tested.
- The container keeps data on tmpfs and runs with `innodb_flush_log_at_trx_commit=0`,
  `sync_binlog=0`, `innodb_doublewrite=0` and no binary log.
- `SERVEX_MYSQL_URL=mysql://user:password@host:port` uses that server and starts nothing.
- To set server settings, override `servex_mysql_settings`. `{"max_connections": 500}` becomes
  `--max_connections=500`.

To run migrations, override `servex_mysql_prepare` in `conftest.py`:

```python
import subprocess

import pytest


@pytest.fixture(scope="session")
def servex_mysql_prepare():
    def prepare(url: str) -> None:
        subprocess.run(["alembic", "upgrade", "head"], env={"DATABASE_URL": url}, check=True)

    return prepare
```

MySQL cannot copy a database the way Postgres copies a template. This has a cost:

- The prepare function runs once per worker, on that worker's database. With 4 workers the
  migrations run 4 times.
- `servex_mysql_clean` drops the database, creates it and runs the prepare function again
  before each test. Use it only when the prepare function is fast. With slow migrations,
  request `servex_mysql` and roll back a transaction in each test.
- The container needs longer to start than Postgres. One measurement: 8 s for `mysql:8.4` and
  4 s for `mariadb:11.4` (one laptop, 2026-12-11).

## Any image

`container_fixture` turns a `Container` into a session fixture. The variable name is the fixture
name:

```python
from pytest_servex import Container, container_fixture

api = container_fixture(Container(image="myorg/api:1.4", ports=(8080,), env={"MODE": "test"}))


def test_health(api):
    endpoint = api.endpoint(8080)  # Endpoint(host='127.0.0.1', port=32773)
```

Pass `ready=` to wait for the service. Speak its protocol (a query, a `PING`, an HTTP request):
Docker accepts TCP connections on the published port before the service listens. Two checks are
built in:

```python
from pytest_servex import Bind, Container, http_ready, log_ready

registry = Container(
    image="registry:2",
    ports=(5000,),
    mounts=(Bind("tests/certs", "/auth"),),  # host path, read-only by default
    ready=http_ready(5000, "/v2/"),  # any answer below 500 counts, 401 included
)
worker = Container(image="myorg/worker:2", ready=log_ready("listening on"))
```

### Restarting a container

A restart gives the container new host ports, and `started` keeps the old ones. Call `refresh`
after the restart:

```python
from pytest_servex import refresh

started = refresh(started)
started.endpoint(5432)  # the port Docker publishes now
```

The Postgres data directory is on tmpfs, and Docker empties tmpfs when a container stops. A restart
starts a new empty database and loses `ALTER SYSTEM` settings. To keep data across a restart, drop
the tmpfs with `replace(POSTGRES, mounts=())`.

## Change the server

To set server settings, override `servex_postgres_settings`, `servex_mysql_settings` or
`servex_valkey_settings` in `conftest.py`. Each returns a dict. Postgres writes
`-c name=value`, MySQL writes `--name=value` and Valkey writes `--name value`. `True` and
`False` become `on` and `off` (Postgres), `ON` and `OFF` (MySQL) or `yes` and `no` (Valkey):

```python
import pytest


@pytest.fixture(scope="session")
def servex_postgres_settings():
    return {"max_locks_per_transaction": 256, "log_min_duration_statement": 200}
```

For anything else (the image, `env`, `mounts`, `ports`), override the `service` fixture. It
returns the `Container` the server starts from, and you take the default as an argument:

```python
from dataclasses import replace

import pytest


@pytest.fixture(scope="session")
def servex_postgres_service(servex_postgres_service):
    command = (*servex_postgres_service.command, "-c", "max_locks_per_transaction=256")
    return replace(servex_postgres_service, command=command)
```

- `servex_postgres_service`, `servex_mysql_service` and `servex_valkey_service` return the
  `Container` the server starts from. The default already has the settings fixture,
  `SERVEX_POSTGRES_IMAGE`, `SERVEX_POSTGRES_ARGS`, `SERVEX_MYSQL_IMAGE` and
  `SERVEX_VALKEY_IMAGE` applied.
- Change `env`, `command`, `image`, `mounts` or any other field with `replace`.
- With `SERVEX_POSTGRES_URL`, `SERVEX_MYSQL_URL` or `SERVEX_VALKEY_URL` set, no container
  starts and the fixture is not used.
- For a flag in CI with no code change, use `SERVEX_POSTGRES_ARGS` instead.

## How Postgres works

1. `servex_postgres_server` starts one Postgres container for the run, with `fsync` off and
   data on tmpfs.
2. `servex_postgres_template` creates the database `servex_template` and runs your prepare
   function on it, once. With `servex_postgres_template_key` it uses `servex_template_<key>`
   and skips both when that database is complete.
3. `servex_postgres` copies the template into one database per worker
   (`CREATE DATABASE servex_f0 TEMPLATE servex_template`). This copies files, so it takes
   milliseconds instead of a migration run. On Postgres 15 or newer the statement ends with
   `STRATEGY = FILE_COPY`. One measurement: 185 ms against 435 ms for the Postgres default
   (`WAL_LOG`) on a 194 MB template, and no difference on an empty one (Postgres 17.12, tmpfs,
   `fsync` off, one machine, 2026-12-11).

Under [pytest-parallex](https://pypi.org/project/pytest-parallex/) steps 1 and 2 run once in
the controller, before the fork.

Under pytest-xdist each worker runs its own session, so the workers agree through a file lock:

- The first worker that needs the server starts the container. The others read its URL from
  a file. The same holds for `servex_valkey`.
- The first worker that needs the template builds it and runs your prepare function. The
  others wait, then copy it.
- The controller removes the container when the run ends, also after Ctrl-C or SIGTERM.
- A worker that is killed loses only its own test. xdist starts a new worker, and that one
  uses the same container. A worker killed inside the prepare function frees the lock, and
  the next worker builds the template again.
- A prepare function that raises fails the Postgres tests of every worker with that message.
  It runs once.
- A worker waits at most 10 minutes for the lock, then raises `ServexError`. Set
  `SERVEX_LOCK_TIMEOUT` (for example `30m`) for longer migrations.

## Outside pytest

Specs are frozen dataclasses. `running` starts one on enter and removes it on exit, so nested
blocks stop in reverse order:

```python
from dataclasses import replace

from pytest_servex import POSTGRES, Network, running

net = Network.unique("app")  # app-3f9c2a1b: a new name on every call
pg = replace(POSTGRES, networks=(net,), alias="db")

with running(net), running(pg) as started:
    print(started.endpoint(5432))  # Endpoint(host='127.0.0.1', port=32771)
```

`start` raises `Conflict` when a network or volume with that name exists, and never takes over a
volume it did not create. A fixed name such as `Network("app")` therefore works in one process
only: the second pytest-xdist worker gets `Conflict`. `Network.unique("app")` and
`Volume.unique("data")` add a random suffix. Other containers still find `pg` by its alias `db`.

Errors subclass the built-in they resemble, and all subclass `ServexError`:

| Error | Also a | When |
|---|---|---|
| `NotReady` | `TimeoutError` | The ready check timed out, or the container exited first. Has `.logs`. |
| `ImageNotFound` | `LookupError` | The image is missing and `pull="never"`, or the pull failed. |
| `NotFound` | `LookupError` | Docker has no such object (HTTP 404). |
| `Conflict` | | A name is taken, or a volume is still in use (HTTP 409). |
| `DockerUnavailable` | `ConnectionError` | The Docker socket is missing or refuses connections, or the TLS handshake failed. |
| `TLSConfigError` | `ValueError` | TLS is asked for and `ca.pem`, `cert.pem` or `key.pem` is missing or unreadable. |

## Configuration

- `SERVEX_POSTGRES_URL`: use this server and start nothing (for example a CI service). It must
  point at a database whose user may create databases.
- `SERVEX_POSTGRES_IMAGE`: the image to start. Default `postgres:17-alpine`. Any tag works
  (`postgres:latest`, `pgvector/pgvector:pg18`): the Postgres version is read from the image.
- `SERVEX_POSTGRES_ARGS`: server flags added after the default ones, split like a shell line:
  `SERVEX_POSTGRES_ARGS="-c max_locks_per_transaction=256"`. Postgres uses the last value of a
  setting, so a flag here also replaces a default such as `fsync=off`. Ignored when
  `SERVEX_POSTGRES_URL` is set.
- `SERVEX_MYSQL_URL`: use this MySQL or MariaDB server and start nothing
  (`mysql://user:password@host:port`). The user must be allowed to create and drop databases.
- `SERVEX_MYSQL_IMAGE`: the image to start. Default `mysql:8.4`. A MariaDB image
  (`mariadb:11.4`) gets `MARIADB_ROOT_PASSWORD`, the variable that image reads.
- `SERVEX_VALKEY_URL`: use this Valkey or Redis server and start nothing
  (`redis://[:password@]host:port`). An external server has 16 databases by default, so at most
  16 workers.
- `SERVEX_VALKEY_IMAGE`: the image to start. Default `valkey/valkey:8-alpine`.
- `SERVEX_IMAGE_PREFIX`: pull images through a registry mirror. See
  [A registry mirror](https://gitlab.com/cardona-oss/pytest-servex/-/blob/main/README.md#a-registry-mirror).
- `SERVEX_MAX_AGE`: also remove pytest-servex containers older than this, for example `2h`.
  Off by default. See
  [A shared Docker host](https://gitlab.com/cardona-oss/pytest-servex/-/blob/main/README.md#a-shared-docker-host).
- `SERVEX_LOCK_TIMEOUT`: how long a pytest-xdist worker waits while another worker starts the
  container or builds the template, for example `30m`. Default `10m`.
- `servex_postgres_load` (ini option, not a variable): SQL files to run on the template. See
  [Load SQL files](https://gitlab.com/cardona-oss/pytest-servex/-/blob/main/README.md#load-sql-files).
- `DOCKER_HOST`: the Docker API, `unix://` or `tcp://`. Podman's Docker-compatible socket is
  meant to work but is not tested yet.
- `DOCKER_TLS_VERIFY`, `DOCKER_CERT_PATH`, `DOCKER_TLS`: TLS for a `tcp://` host. See
  [TLS](https://gitlab.com/cardona-oss/pytest-servex/-/blob/main/README.md#tls).
- `SERVEX_HOST`: where tests connect to published ports. Default: `127.0.0.1` for a unix socket,
  the host name of `DOCKER_HOST` for `tcp://`. Set it only when the ports are on another address.
- `SERVEX_MISSING`: `skip` skips a test whose setup cannot reach Docker. Default `error`. The
  option `--servex-missing=skip` does the same. See
  [Without Docker](https://gitlab.com/cardona-oss/pytest-servex/-/blob/main/README.md#without-docker).

### A registry mirror

Docker Hub limits pulls, and CI reaches the limit first. Set `SERVEX_IMAGE_PREFIX` to pull
through a mirror, with no change to the image names in your code:

```bash
export SERVEX_IMAGE_PREFIX=mirror.example/hub
```

| Image | Docker is asked for |
|---|---|
| `postgres:17-alpine` | `mirror.example/hub/postgres:17-alpine` |
| `valkey/valkey:8-alpine` | `mirror.example/hub/valkey/valkey:8-alpine` |
| `ghcr.io/a/b:1` | `ghcr.io/a/b:1` (it names a registry) |
| `localhost:5000/x` | `localhost:5000/x` (it names a registry) |

- The prefix goes on every image with no registry host: the default images, the
  `SERVEX_*_IMAGE` variables and your own `Container` specs.
- A name has a registry host when the part before the first `/` has a `.` or a `:`, or is
  `localhost`.
- Only the prefix and a `/` are added. A mirror that wants `library/postgres` needs that name
  in the image: `SERVEX_POSTGRES_IMAGE=library/postgres:17-alpine`.
- pytest-servex sends no registry credentials. For a mirror that needs a login, pull the
  image before the run (`docker pull mirror.example/hub/postgres:17-alpine`): an image that
  is local is not pulled again.

### Without Docker

pytest-servex adds the marker `servex` to every test that requests a servex fixture, directly
or through another fixture. That covers the built-in fixtures and `container_fixture` fixtures.

Run only the tests that need no container:

```bash
pytest -m "not servex"
```

Or run everything and skip the tests whose setup cannot reach Docker:

```bash
SERVEX_MISSING=skip pytest
```

- The skip applies when Docker's socket is missing or refuses the connection
  (`DockerUnavailable`). Any other error stays an error.
- A fixture of your own that calls `running()` gets the skip, and not the marker: add
  `@pytest.mark.servex` to its tests yourself.
- The marker is also set when `SERVEX_POSTGRES_URL` or `SERVEX_VALKEY_URL` points at a server
  and no container starts.

### TLS

Set `DOCKER_TLS_VERIFY=1` and `DOCKER_CERT_PATH` to use a daemon that requires TLS:

```bash
export DOCKER_HOST=tcp://docker:2376
export DOCKER_TLS_VERIFY=1
export DOCKER_CERT_PATH=/certs/client
```

The variables mean what they mean to the `docker` command:

| Variable | Effect |
|---|---|
| `DOCKER_TLS_VERIFY` | Any non-empty value (`0` and `false` too) turns TLS on. The daemon's certificate must be signed by `ca.pem` and must name the host in `DOCKER_HOST`. |
| `DOCKER_CERT_PATH` | The directory with `ca.pem`, `cert.pem` (client certificate) and `key.pem` (its key). Default: `DOCKER_CONFIG`, then `~/.docker`. Alone it does not turn TLS on. |
| `DOCKER_TLS` | Non-empty, with `DOCKER_TLS_VERIFY` empty: TLS with the client certificate, but the daemon's certificate is not checked. Use it only on a network you trust. |

- No TLS variable means plain HTTP, also on port 2376. The port never turns TLS on.
- A missing file raises `TLSConfigError`, which names the variable and the file. pytest-servex
  never falls back to plain HTTP.
- A unix socket ignores the three variables.
- The minimum is TLS 1.2. Only `ca.pem` is trusted, not the system certificates.
- `cert.pem` and `key.pem` are required. The `docker` command connects without them when both
  are absent; pytest-servex raises `TLSConfigError`.

### Docker in Docker on GitLab CI

The `docker:dind` service has two modes. Both work. In both, the API and the published ports are
on the service host `docker`, so `SERVEX_HOST` is not needed.

With TLS, the service's default. The service writes the client files to `/certs/client`. The
runner must share that directory with the job (`volumes = ["/certs/client", "/cache"]` in its
`config.toml`; GitLab.com hosted runners have it):

```yaml
test:
  image: ghcr.io/astral-sh/uv:python3.12-bookworm-slim
  services:
    - name: docker:dind
      alias: docker
  variables:
    DOCKER_HOST: tcp://docker:2376
    DOCKER_TLS_CERTDIR: "/certs"
    DOCKER_CERT_PATH: "/certs/client"
    DOCKER_TLS_VERIFY: "1"
  script:
    - uv sync --frozen
    - uv run pytest
```

Without TLS. An empty `DOCKER_TLS_CERTDIR` makes the service listen on plain `tcp://docker:2375`
and write no certificates:

```yaml
test:
  image: ghcr.io/astral-sh/uv:python3.12-bookworm-slim
  services:
    - name: docker:dind
      alias: docker
  variables:
    DOCKER_HOST: tcp://docker:2375
    DOCKER_TLS_CERTDIR: ""
  script:
    - uv sync --frozen
    - uv run pytest
```

Both need a runner that allows privileged services. A job image that is not `docker` does not set
`DOCKER_HOST`, `DOCKER_TLS_VERIFY` or `DOCKER_CERT_PATH` for you: set them as above.

A bind mount (`Bind`) names a path on the daemon's machine. With `docker:dind` that is the service
container, not the job, so files of the job are not visible through a `Bind`.

This repository runs both modes in its own pipeline: the jobs `dind-tls` and `dind-plain` in
[.gitlab-ci.yml](https://gitlab.com/cardona-oss/pytest-servex/-/blob/main/.gitlab-ci.yml).

## Cancelled runs

A cancelled CI job and `kill` send SIGTERM. pytest-servex handles it: pytest stops, fixture
teardown removes the containers, and the exit code is 143.

- A second SIGTERM ends the process at once, with no teardown.
- The handler is installed only when SIGTERM has Python's default handler. Your own handler,
  or another plugin's, is never replaced. The default comes back when the session ends.
- SIGKILL cannot be handled. The next run removes what such a run left.

### A shared Docker host

The next run finds leftovers by host name and pid namespace. On a CI runner with a mounted
Docker socket every job has a new host name, so the containers of a killed job stay. Set
`SERVEX_MAX_AGE` to remove them by age:

```bash
export SERVEX_MAX_AGE=2h
```

- Every run then also removes pytest-servex containers created more than 2 hours ago, from
  any job.
- The value is a number of seconds (`90`) or a number with `s`, `m`, `h` or `d` (`30m`, `2h`,
  `1d`). Another value stops the run with an error that names it.
- Off by default. It also removes the container of another job that is still running and is
  older than the age, so set it above your longest run.
- A container of a live run on the same host name and pid namespace is never removed,
  whatever its age. That covers the run itself.
- Only containers are removed by age, not networks or volumes.
- The age is the container's creation time on the Docker daemon's clock, read against the
  clock of the machine that runs pytest.

## Why pytest-servex

The alternative is [testcontainers-python](https://pypi.org/project/testcontainers/). The
differences:

- No Ryuk container. Containers carry labels with the run's pid, pid namespace and host name.
  The next run in the same pid namespace removes the containers of runs that were killed.
- No Docker client crosses a fork. Fixtures hand workers plain URL strings.
- A template database and one copy per worker are built in, not left to each `conftest.py`.

Use testcontainers when you need its broader set of built-in services or its Java/Go/Node
implementations.

## Key features

- `servex_postgres`: one Postgres database per worker, cloned from a template in milliseconds.
- `servex_postgres_clean`: a fresh copy of the template before each test (faster than
  TRUNCATE in one measurement of 66 tables).
- `servex_postgres_template_key`: keep the migrated template on a long-lived server, and run
  the migrations only when their files change.
- `servex_postgres_factory`: more databases per worker, by name, copied from any template.
- `servex_mysql`: one MySQL or MariaDB database per worker, on one server on tmpfs.
- `servex_valkey`: one Valkey or Redis database number per worker, flushed on start and end.
- `servex_valkey_clean`: the same database, flushed before each test.
- `container_fixture`: turns any Docker image into a session-scoped pytest fixture.
- `running`: starts and stops containers outside pytest with a context manager.
- `http_ready` and `log_ready`: wait for a service before tests start.
- Automatic cleanup of containers from killed runs, no Ryuk sidecar.
- SIGTERM (a cancelled CI job) runs fixture teardown, so the containers are removed.
- Works with pytest-parallex and pytest-xdist: one Postgres, MySQL or Valkey container and one
  Postgres template for the run.
- No Docker SDK: talks to the Docker API with the standard library only.

## Limits

- Podman's Docker-compatible socket is meant to work but is not tested yet.
- pytest-xdist: a `container_fixture` container still starts once per worker. Only the
  Postgres, MySQL and Valkey servers and the Postgres template are shared.
- MySQL and MariaDB have no template: the prepare function runs once per worker database.
- pytest-xdist workers on another machine (`--tx ssh=...`) each start their own containers.
- A `tcp://` `DOCKER_HOST` is plain HTTP unless `DOCKER_TLS_VERIFY` or `DOCKER_TLS` is set. See
  [TLS](https://gitlab.com/cardona-oss/pytest-servex/-/blob/main/README.md#tls). Without them, use a unix socket or a trusted network.
- TLS needs a client certificate (`cert.pem`, `key.pem`). A key with a passphrase is not
  supported.
- `ssh://` hosts and Docker contexts are not supported: only `DOCKER_HOST`.

## Links

- Documentation: <https://cardona-oss.gitlab.io/pytest-servex/>
- [API reference](https://cardona-oss.gitlab.io/pytest-servex/api/)
- Repository: <https://gitlab.com/cardona-oss/pytest-servex>
- PyPI: <https://pypi.org/project/pytest-servex/>
- Changelog: [CHANGELOG.md](https://gitlab.com/cardona-oss/pytest-servex/-/blob/main/CHANGELOG.md)

## Contributing

```bash
uv sync
make install-hooks
```

Then `make check` runs lint, format-check, typecheck and tests. The developer setup and
release process are in
[CONTRIBUTING.md](https://gitlab.com/cardona-oss/pytest-servex/-/blob/main/CONTRIBUTING.md).

## License

MIT © Jorge Cardona. See [LICENSE](https://gitlab.com/cardona-oss/pytest-servex/-/blob/main/LICENSE).
