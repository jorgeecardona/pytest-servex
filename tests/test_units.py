"""Tests for the pure functions: no Docker, no Postgres."""

import os
import time
from pathlib import Path
from typing import Any

import pytest

from pytest_servex import errors, lifecycle, postgres, valkey
from pytest_servex._engine import DockerHost, demux_logs
from pytest_servex.postgres import PostgresDatabase, PostgresServer
from pytest_servex.spec import Bind, Container, Mount, Network, Tmpfs, Volume
from tests.fake_engine import FakeEngine, use_fake_engine


@pytest.mark.parametrize(
    ("docker_host", "expected"),
    [
        (None, DockerHost("unix", "/var/run/docker.sock", 0, "127.0.0.1")),
        ("", DockerHost("unix", "/var/run/docker.sock", 0, "127.0.0.1")),
        ("unix:///run/podman.sock", DockerHost("unix", "/run/podman.sock", 0, "127.0.0.1")),
        ("tcp://10.0.0.5:2376", DockerHost("tcp", "10.0.0.5", 2376, "10.0.0.5")),
        ("tcp://box", DockerHost("tcp", "box", 2375, "box")),
    ],
)
def test_docker_host_from_env(docker_host: str | None, expected: DockerHost) -> None:
    assert DockerHost.from_env(docker_host) == expected


def test_servex_host_overrides_where_tests_connect() -> None:
    host = DockerHost.from_env("tcp://docker:2375", published_host="10.1.2.3")
    assert (host.address, host.published_host) == ("docker", "10.1.2.3")
    assert DockerHost.from_env(None, published_host="gw").published_host == "gw"


def test_ssh_docker_host_is_refused() -> None:
    with pytest.raises(ValueError, match="unsupported DOCKER_HOST"):
        DockerHost.from_env("ssh://me@box")


def test_stale_only_when_same_host_same_pid_namespace_and_dead() -> None:
    labels = {lifecycle.LABEL_HOST: "here", lifecycle.LABEL_PIDNS: "pid:[1]"}
    assert lifecycle.is_stale(labels, "here", "pid:[1]", pid_alive=False)
    assert not lifecycle.is_stale(labels, "here", "pid:[1]", pid_alive=True)
    assert not lifecycle.is_stale(labels, "elsewhere", "pid:[1]", pid_alive=False)
    assert not lifecycle.is_stale(labels, "here", "pid:[2]", pid_alive=False)  # (#11)
    unlabelled = {lifecycle.LABEL_HOST: "here"}  # made by 0.4.5 or older
    assert not lifecycle.is_stale(unlabelled, "here", "pid:[1]", pid_alive=False)
    assert lifecycle.is_stale(unlabelled, "here", "", pid_alive=False)  # no /proc: as before


def test_run_labels_name_the_pid_namespace() -> None:
    labels = lifecycle.run_labels()
    assert labels[lifecycle.LABEL_PIDNS] == str(Path("/proc/self/ns/pid").readlink())
    assert labels[lifecycle.LABEL_PID] == str(os.getpid())


DEAD_PID = "999999999"  # above pid_max: never a live process


def _listing(container_labels: dict[str, str]) -> dict[str, object]:
    """Docker's answers to the three list requests of ``remove_stale``: one container."""
    return {
        "/containers/json": [{"Id": "c1", "Labels": container_labels}],
        "/networks": [],
        "/volumes": {"Volumes": None},
    }


def test_remove_stale_keeps_a_live_container_of_another_pid_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Another session on this Docker has our hostname and its own pid namespace
    # (a container with --network host). Its pid means nothing here, so it looks dead.
    theirs = {
        **lifecycle.run_labels(),
        lifecycle.LABEL_PID: DEAD_PID,
        lifecycle.LABEL_PIDNS: "pid:[1]",
    }
    listing = _listing(theirs)
    fake = use_fake_engine(monkeypatch, lambda _method, path: listing[path])
    assert lifecycle.remove_stale() == 0
    assert [call for call in fake.calls if call[0] == "DELETE"] == []


def test_remove_stale_removes_a_dead_run_of_this_pid_namespace(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listing = _listing({**lifecycle.run_labels(), lifecycle.LABEL_PID: DEAD_PID})
    fake = use_fake_engine(monkeypatch, lambda _method, path: listing.get(path))
    assert lifecycle.remove_stale() == 1
    assert ("DELETE", "/containers/c1") in fake.calls


def test_remove_stale_passes_when_another_session_removes_the_same_container(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    listing = _listing({**lifecycle.run_labels(), lifecycle.LABEL_PID: DEAD_PID})

    def handler(method: str, path: str) -> object:
        if method == "DELETE":  # the answer to the second of two DELETE requests
            raise errors.Conflict(409, "removal of container c1 is already in progress")
        return listing[path]

    fake = use_fake_engine(monkeypatch, handler)
    assert lifecycle.remove_stale() == 0  # the other session removed it, not this one
    assert ("DELETE", "/containers/c1") in fake.calls


def test_remove_stale_skips_a_network_whose_container_is_still_being_removed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Another session is removing the container, so Docker still counts it on the
    # network and answers 403 (active endpoints), not 409 (#11).
    dead = {**lifecycle.run_labels(), lifecycle.LABEL_PID: DEAD_PID}
    listing = {**_listing(dead), "/networks": [{"Id": "n1", "Labels": dead}]}

    def handler(method: str, path: str) -> object:
        if (method, path) == ("DELETE", "/containers/c1"):
            raise errors.Conflict(409, "removal of container c1 is already in progress")
        if (method, path) == ("DELETE", "/networks/n1"):
            raise errors.DockerError(403, "network n1 has active endpoints")
        return listing[path]

    fake = use_fake_engine(monkeypatch, handler)
    assert lifecycle.remove_stale() == 0
    assert ("DELETE", "/networks/n1") in fake.calls


def test_remove_stale_raises_other_docker_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    listing = _listing({**lifecycle.run_labels(), lifecycle.LABEL_PID: DEAD_PID})

    def handler(method: str, path: str) -> object:
        if method == "DELETE":
            raise errors.DockerError(500, "boom")
        return listing[path]

    use_fake_engine(monkeypatch, handler)
    with pytest.raises(errors.DockerError, match="boom"):
        lifecycle.remove_stale()


@pytest.mark.parametrize(
    ("text", "seconds"),
    [
        ("90", 90),
        ("90s", 90),
        ("30m", 1800),
        ("2h", 7200),
        ("1d", 86400),
        ("1.5h", 5400),
        ("0.5", 0.5),
        ("2H", 7200),
        (" 2h ", 7200),
        ("2 h", 7200),
    ],
)
def test_parse_duration(text: str, seconds: float) -> None:
    assert lifecycle.parse_duration(text) == seconds  # (#25)


@pytest.mark.parametrize(
    "text", ["", " ", "h", "2x", "two hours", "-1", "-2h", "1h30m", "2hh", "0", "0h", "1e3", ".5"]
)
def test_parse_duration_refuses_bad_input(text: str) -> None:
    with pytest.raises(errors.ServexError, match="not a duration") as raised:
        lifecycle.parse_duration(text)
    assert repr(text) in str(raised.value)


def test_max_age_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(lifecycle.ENV_MAX_AGE, raising=False)
    assert lifecycle.max_age_from_env() is None
    monkeypatch.setenv(lifecycle.ENV_MAX_AGE, "")
    assert lifecycle.max_age_from_env() is None
    monkeypatch.setenv(lifecycle.ENV_MAX_AGE, "2h")
    assert lifecycle.max_age_from_env() == 7200
    monkeypatch.setenv(lifecycle.ENV_MAX_AGE, "soon")
    with pytest.raises(errors.ServexError, match="SERVEX_MAX_AGE is not a duration: 'soon'"):
        lifecycle.max_age_from_env()


def test_live_here_only_with_this_host_this_pid_namespace_and_a_live_pid() -> None:
    here = {lifecycle.LABEL_HOST: "here", lifecycle.LABEL_PIDNS: "pid:[1]"}
    other_host = {lifecycle.LABEL_HOST: "job-42", lifecycle.LABEL_PIDNS: "pid:[1]"}
    other_ns = {lifecycle.LABEL_HOST: "here", lifecycle.LABEL_PIDNS: "pid:[2]"}
    assert lifecycle.is_live_here(here, "here", "pid:[1]", pid_alive=True)
    assert not lifecycle.is_live_here(here, "here", "pid:[1]", pid_alive=False)
    assert not lifecycle.is_live_here(other_host, "here", "pid:[1]", pid_alive=True)
    assert not lifecycle.is_live_here(other_ns, "here", "pid:[1]", pid_alive=True)
    assert not lifecycle.is_live_here({}, "here", "pid:[1]", pid_alive=True)


def test_expired_only_when_older_and_not_of_a_live_run_here() -> None:
    assert lifecycle.is_expired(7201, 7200, live_here=False)
    assert not lifecycle.is_expired(7200, 7200, live_here=False)  # not older
    assert not lifecycle.is_expired(10**9, None, live_here=False)  # off by default
    assert not lifecycle.is_expired(10**9, 1, live_here=True)  # a live run here: never (#25)


def _aged_listing(*containers: tuple[str, dict[str, str], float]) -> dict[str, object]:
    """Docker's answers to the list requests: containers as (id, labels, age in seconds)."""
    now = time.time()
    return {
        "/containers/json": [
            {"Id": name, "Labels": labels, "Created": int(now - age)}
            for name, labels, age in containers
        ],
        "/networks": [],
        "/volumes": {"Volumes": None},
    }


OTHER_JOB = {
    lifecycle.LABEL: "1",
    lifecycle.LABEL_PID: "7",
    lifecycle.LABEL_HOST: "runner-job-42",
    lifecycle.LABEL_PIDNS: "pid:[42]",
}


def _deleted(fake: FakeEngine) -> list[str]:
    return [path for method, path in fake.calls if method == "DELETE"]


def test_remove_stale_with_a_max_age_removes_old_containers_of_other_hosts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(lifecycle.ENV_MAX_AGE, raising=False)
    listing = _aged_listing(
        ("old", OTHER_JOB, 3 * 3600),
        ("young", OTHER_JOB, 600),
        ("mine", lifecycle.run_labels(), 3 * 3600),  # this run, older than the age
    )
    fake = use_fake_engine(monkeypatch, lambda _method, path: listing.get(path))
    assert lifecycle.remove_stale(max_age=7200) == 1
    assert _deleted(fake) == ["/containers/old"]  # (#25)


def test_remove_stale_reads_the_max_age_from_the_variable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(lifecycle.ENV_MAX_AGE, "2h")
    listing = _aged_listing(("old", OTHER_JOB, 3 * 3600), ("young", OTHER_JOB, 3600))
    fake = use_fake_engine(monkeypatch, lambda _method, path: listing.get(path))
    assert lifecycle.remove_stale() == 1
    assert _deleted(fake) == ["/containers/old"]


def test_remove_stale_without_a_max_age_keeps_old_containers_of_other_hosts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv(lifecycle.ENV_MAX_AGE, raising=False)
    listing = _aged_listing(("old", OTHER_JOB, 30 * 86400))
    fake = use_fake_engine(monkeypatch, lambda _method, path: listing.get(path))
    assert lifecycle.remove_stale() == 0
    assert _deleted(fake) == []


def test_remove_stale_with_a_bad_max_age_raises_before_any_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(lifecycle.ENV_MAX_AGE, "2 hours")
    fake = use_fake_engine(monkeypatch, lambda _method, _path: None)
    with pytest.raises(errors.ServexError, match="SERVEX_MAX_AGE"):
        lifecycle.remove_stale()
    assert fake.calls == []


def test_demux_logs_strips_frame_headers() -> None:
    frame = b"\x01\x00\x00\x00\x00\x00\x00\x03abc" + b"\x02\x00\x00\x00\x00\x00\x00\x02de"
    assert demux_logs(frame) == "abcde"
    assert demux_logs(b"plain tty text") == "plain tty text"


@pytest.mark.parametrize(
    ("image", "expected"),
    [
        ("postgres", ("postgres", "latest")),
        ("postgres:17-alpine", ("postgres", "17-alpine")),
        ("registry:5000/team/pg", ("registry:5000/team/pg", "latest")),
        ("registry:5000/team/pg:1.2", ("registry:5000/team/pg", "1.2")),
    ],
)
def test_split_image(image: str, expected: tuple[str, str]) -> None:
    assert lifecycle.split_image(image) == expected


MIRROR = "mirror.example/hub"


@pytest.mark.parametrize(
    ("image", "prefix", "expected"),
    [
        ("postgres:17-alpine", MIRROR, "mirror.example/hub/postgres:17-alpine"),
        ("postgres", MIRROR, "mirror.example/hub/postgres"),
        ("library/x", MIRROR, "mirror.example/hub/library/x"),
        ("valkey/valkey:8-alpine", MIRROR, "mirror.example/hub/valkey/valkey:8-alpine"),
        ("myorg/team/api:1.4", MIRROR, "mirror.example/hub/myorg/team/api:1.4"),
        ("postgres@sha256:ab12", MIRROR, "mirror.example/hub/postgres@sha256:ab12"),
        ("library/x:1@sha256:ab12", MIRROR, "mirror.example/hub/library/x:1@sha256:ab12"),
        # A registry host in the name: never changed.
        ("ghcr.io/a/b", MIRROR, "ghcr.io/a/b"),
        ("ghcr.io/a/b:1@sha256:ab12", MIRROR, "ghcr.io/a/b:1@sha256:ab12"),
        ("docker.io/library/postgres:17", MIRROR, "docker.io/library/postgres:17"),
        ("localhost/x", MIRROR, "localhost/x"),
        ("localhost:5000/x", MIRROR, "localhost:5000/x"),
        ("registry:5000/team/pg:1.2", MIRROR, "registry:5000/team/pg:1.2"),
        ("mirror.example/hub/postgres:17", MIRROR, "mirror.example/hub/postgres:17"),
        # The prefix: empty is off, and one slash joins the two parts.
        ("postgres:17-alpine", "", "postgres:17-alpine"),
        ("postgres:17-alpine", "   ", "postgres:17-alpine"),
        ("postgres:17-alpine", "mirror.example/hub/", "mirror.example/hub/postgres:17-alpine"),
        ("postgres:17-alpine", " mirror.example/hub/ ", "mirror.example/hub/postgres:17-alpine"),
        ("postgres:17-alpine", "mirror.example:5000", "mirror.example:5000/postgres:17-alpine"),
        ("localhost:5000/x", "mirror.example/hub/", "localhost:5000/x"),
    ],
)
def test_with_image_prefix(image: str, prefix: str, expected: str) -> None:
    assert lifecycle.with_image_prefix(image, prefix) == expected  # (#27)


def test_mirrored_reads_the_variable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(lifecycle.ENV_IMAGE_PREFIX, raising=False)
    assert lifecycle.mirrored("postgres:17") == "postgres:17"
    monkeypatch.setenv(lifecycle.ENV_IMAGE_PREFIX, MIRROR)
    assert lifecycle.mirrored("postgres:17") == "mirror.example/hub/postgres:17"


def _start_answers(method: str, path: str) -> Any:
    """Docker's answers to the requests of ``start(Container(...))``."""
    if path == "/containers/create":
        return {"Id": "c1"}
    if path == "/containers/c1/json":
        return {"NetworkSettings": {"Ports": {}}}
    return None


def test_image_prefix_is_used_in_the_pull_and_in_the_create(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(lifecycle.ENV_IMAGE_PREFIX, MIRROR)
    fake = use_fake_engine(monkeypatch, _start_answers)
    spec = Container(image="postgres:17-alpine", pull="always")
    started = lifecycle.start(spec)
    pull, create = fake.requests[0], fake.requests[1]
    assert (pull.path, pull.query) == (
        "/images/create",
        {"fromImage": "mirror.example/hub/postgres", "tag": "17-alpine"},
    )
    assert (create.path, create.body["Image"]) == (
        "/containers/create",
        "mirror.example/hub/postgres:17-alpine",
    )
    assert started.spec == spec  # the result keeps the name the user wrote (#27)


def test_image_prefix_is_used_when_a_missing_image_is_pulled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(lifecycle.ENV_IMAGE_PREFIX, MIRROR)
    creates: list[bool] = []

    def handler(method: str, path: str) -> Any:
        if path == "/containers/create":
            creates.append(True)
            if len(creates) == 1:
                raise errors.NotFound(404, "No such image")
        return _start_answers(method, path)

    fake = use_fake_engine(monkeypatch, handler)
    lifecycle.start(Container(image="valkey/valkey:8-alpine"))
    assert fake.requests[1].query == {
        "fromImage": "mirror.example/hub/valkey/valkey",
        "tag": "8-alpine",
    }
    assert fake.requests[2].body["Image"] == "mirror.example/hub/valkey/valkey:8-alpine"


def test_no_image_prefix_leaves_the_requests_as_before(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(lifecycle.ENV_IMAGE_PREFIX, raising=False)
    fake = use_fake_engine(monkeypatch, _start_answers)
    lifecycle.start(Container(image="postgres:17-alpine", pull="always"))
    assert fake.requests[0].query == {"fromImage": "postgres", "tag": "17-alpine"}
    assert fake.requests[1].body["Image"] == "postgres:17-alpine"


def test_image_env_uses_the_image_prefix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(lifecycle.ENV_IMAGE_PREFIX, MIRROR)
    fake = use_fake_engine(monkeypatch, lambda _method, _path: {"Config": {"Env": []}})
    lifecycle.image_env("postgres:18")
    assert fake.calls == [("GET", "/images/mirror.example/hub/postgres:18/json")]


def test_container_create_body() -> None:
    net, other = Network("n1"), Network("n2")
    spec = Container(
        image="img:1",
        ports=(5432,),
        env={"B": "2", "A": "1"},
        command=("run",),
        mounts=(Tmpfs("/data", "size=64m"), Mount(Volume("v"), "/v")),
        networks=(net, other),
        alias="db",
        memory=256,
        host_config={"CapAdd": ["NET_ADMIN"]},
    )
    body = lifecycle.container_create_body(spec, {"l": "1"}, "127.0.0.1")
    assert body["Env"] == ["A=1", "B=2"]
    assert body["Cmd"] == ["run"]
    assert body["ExposedPorts"] == {"5432/tcp": {}}
    host = body["HostConfig"]
    assert host["PortBindings"] == {"5432/tcp": [{"HostIp": "127.0.0.1", "HostPort": ""}]}
    assert host["Tmpfs"] == {"/data": "size=64m"}
    assert host["Mounts"] == [{"Type": "volume", "Source": "v", "Target": "/v"}]
    assert host["NetworkMode"] == "n1"
    assert host["Memory"] == 256
    assert host["CapAdd"] == ["NET_ADMIN"]
    assert body["NetworkingConfig"] == {"EndpointsConfig": {"n1": {"Aliases": ["db"]}}}


def test_container_spec_is_frozen_and_hashable() -> None:
    a = Container(image="x", env={"B": "2", "A": "1"})
    b = Container(image="x", env={"A": "1", "B": "2"})
    assert a == b
    assert hash(a) == hash(b)
    assert list(a.env) == ["A", "B"]
    with pytest.raises(TypeError):
        a.env["C"] = "3"  # type: ignore[index]


@pytest.mark.parametrize(
    ("status", "kind", "builtin"),
    [
        (404, errors.NotFound, LookupError),
        (409, errors.Conflict, errors.DockerError),
        (500, errors.DockerError, errors.ServexError),
    ],
)
def test_docker_error_maps_status(status: int, kind: type, builtin: type) -> None:
    err = errors.docker_error(status, "boom")
    assert type(err) is kind
    assert isinstance(err, builtin)
    assert err.status == status


def test_not_ready_is_a_timeout_error() -> None:
    assert issubclass(errors.NotReady, TimeoutError)
    assert issubclass(errors.DockerUnavailable, ConnectionError)


def test_with_database_keeps_credentials_and_query() -> None:
    url = "postgresql://u:p@h:5432/postgres?sslmode=disable"
    assert postgres.with_database(url, "db1") == "postgresql://u:p@h:5432/db1?sslmode=disable"


@pytest.mark.parametrize("name", ["Upper", "has-dash", "1starts_digit", 'x"; DROP', "a" * 64])
def test_unsafe_identifier_is_refused(name: str) -> None:
    with pytest.raises(ValueError, match="not a safe database name"):
        postgres.check_identifier(name)


@pytest.mark.parametrize(
    ("worker", "expected"),
    [("main", "servex_main"), ("f0", "servex_f0"), ("gw1", "servex_gw1"), ("W-2", "servex_w_2")],
)
def test_worker_database_name(worker: str, expected: str) -> None:
    assert postgres.worker_database_name("servex", worker) == expected


@pytest.mark.parametrize(
    ("worker", "name", "expected"),
    [
        ("f0", "analytics", "servex_f0_analytics"),
        ("gw1", "tenant_2", "servex_gw1_tenant_2"),
        ("main", "2", "servex_main_2"),
    ],
)
def test_named_database_name(worker: str, name: str, expected: str) -> None:
    assert postgres.named_database_name("servex", worker, name) == expected  # (#22)


@pytest.mark.parametrize("name", ["", "Analytics", "a-b", "a b", 'a"b', "x" * 60])
def test_named_database_name_refuses_an_unsafe_part(name: str) -> None:
    with pytest.raises(ValueError, match="not a safe database name"):
        postgres.named_database_name("servex", "f0", name)


@pytest.mark.parametrize(
    ("image", "data"),
    [
        ("postgres:17-alpine", "/var/lib/postgresql/data"),
        ("postgres:16.4", "/var/lib/postgresql/data"),
        ("postgres:18", "/var/lib/postgresql"),
        ("postgres:18-alpine", "/var/lib/postgresql"),
        ("pgvector/pgvector:pg18", "/var/lib/postgresql"),
        ("my.registry/postgres", "/var/lib/postgresql/data"),
    ],
)
def test_postgres_image_moves_tmpfs_for_18(image: str, data: str) -> None:
    service = postgres.postgres_image(image)
    assert service.image == image
    assert service.mounts == (Tmpfs(data),)


PG18_ENV = (
    "PATH=/usr/lib/postgresql/18/bin",
    "PG_MAJOR=18",
    "PGDATA=/var/lib/postgresql/18/docker",
)
PG17_ENV = ("PATH=/usr/local/bin", "PG_MAJOR=17", "PGDATA=/var/lib/postgresql/data")


@pytest.mark.parametrize(
    ("env", "major"),
    [
        (PG18_ENV, 18),
        (PG17_ENV, 17),
        (("PG_MAJOR=devel",), None),
        (("NOT_PG_MAJOR=18", "PATH=/x"), None),
        ((), None),
    ],
)
def test_major_from_env(env: tuple[str, ...], major: int | None) -> None:
    assert postgres.major_from_env(env) == major


@pytest.mark.parametrize(
    ("image", "major"),
    [
        ("postgres", None),
        ("postgres:latest", None),
        ("postgres:alpine", None),
        ("postgres:alpine3.21", None),
        ("postgres:17-alpine", 17),
        ("postgres:16.4", 16),
        ("postgres:18.1-alpine", 18),
        ("pgvector/pgvector:pg18", 18),
        ("pgvector/pgvector:0.8.1-pg17", 17),
        ("timescale/timescaledb:latest-pg18", 18),
        ("postgis/postgis:18-3.6", 18),
        ("registry:5000/team/pg", None),
        ("registry:5000/team/pg:18", 18),
        ("postgres@sha256:18ab", None),
        ("postgres:18@sha256:ab", 18),
    ],
)
def test_major_from_tag(image: str, major: int | None) -> None:
    assert postgres.major_from_tag(image) == major


@pytest.mark.parametrize(
    ("image", "env", "data"),
    [
        ("postgres:latest", PG18_ENV, "/var/lib/postgresql"),
        ("postgres", PG18_ENV, "/var/lib/postgresql"),
        ("postgres@sha256:ab", PG18_ENV, "/var/lib/postgresql"),
        ("postgres:latest", PG17_ENV, "/var/lib/postgresql/data"),
        ("mirror/pg:18", PG17_ENV, "/var/lib/postgresql/data"),  # the config wins over the tag
        ("built/from-source:pg18", ("PATH=/x",), "/var/lib/postgresql"),  # no PG_MAJOR: the tag
    ],
)
def test_postgres_image_reads_the_major_from_the_image_config(
    image: str, env: tuple[str, ...], data: str
) -> None:
    assert postgres.postgres_image(image, env).mounts == (Tmpfs(data),)  # (#8)


def test_image_env_reads_the_config_of_a_local_image(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = use_fake_engine(monkeypatch, lambda _method, _path: {"Config": {"Env": list(PG18_ENV)}})
    assert lifecycle.image_env("pgvector/pgvector:pg18") == PG18_ENV
    assert fake.calls == [("GET", "/images/pgvector/pgvector:pg18/json")]


def test_image_env_pulls_an_image_that_is_not_local(monkeypatch: pytest.MonkeyPatch) -> None:
    pulled: list[bool] = []

    def handler(method: str, path: str) -> dict[str, object]:
        if path == "/images/create":
            pulled.append(True)
        elif not pulled:
            raise errors.NotFound(404, "No such image")
        return {"Config": {"Env": None}}  # an image with no environment

    fake = use_fake_engine(monkeypatch, handler)
    assert lifecycle.image_env("postgres:latest") == ()
    assert [path for _, path in fake.calls] == [
        "/images/postgres:latest/json",
        "/images/create",
        "/images/postgres:latest/json",
    ]


@pytest.mark.parametrize(
    ("version_num", "strategy", "expected"),
    [
        (170012, None, "FILE_COPY"),
        (150000, None, "FILE_COPY"),
        (150000, "WAL_LOG", "WAL_LOG"),
        (140019, None, None),  # the keyword is a syntax error before Postgres 15 (#20)
        (140019, "FILE_COPY", None),
        (0, None, None),
    ],
)
def test_clone_strategy_follows_the_server_version(
    version_num: int, strategy: postgres.CloneStrategy | None, expected: str | None
) -> None:
    assert postgres.clone_strategy(version_num, strategy) == expected


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("postgresql://servex:servex@127.0.0.1:32768/db", ("127.0.0.1", 32768, "servex", "servex")),
        # Percent-encoded user and password are decoded (#23).
        (
            "postgresql://us%40er:p%40ss%2Fw%3Ard@db.test:5433/x",
            ("db.test", 5433, "us@er", "p@ss/w:rd"),
        ),
        ("postgres://db.test/x", ("db.test", 5432, "", "")),
        ("postgresql://user@[::1]:6000/x?sslmode=require", ("::1", 6000, "user", "")),
        ("postgresql://%2Fvar%2Frun%2Fpostgresql/x", ("/var/run/postgresql", 5432, "", "")),
        ("postgresql:///x", ("", 5432, "", "")),
    ],
)
def test_host_port_user_password_come_from_the_url(
    url: str, expected: tuple[str, int, str, str]
) -> None:
    for parsed in (PostgresDatabase(name="x", url=url), PostgresServer(url=url)):
        assert (parsed.host, parsed.port, parsed.user, parsed.password) == expected


def test_sqlalchemy_url() -> None:
    database = PostgresDatabase(name="d", url="postgresql://u:p@h:1/d")
    assert database.sqlalchemy_url() == "postgresql+psycopg://u:p@h:1/d"
    assert database.sqlalchemy_url("asyncpg") == "postgresql+asyncpg://u:p@h:1/d"


def test_resp_encoding() -> None:
    assert valkey.encode("SET", "k", "vé") == b"*3\r\n$3\r\nSET\r\n$1\r\nk\r\n$3\r\nv\xc3\xa9\r\n"


@pytest.mark.parametrize(
    ("worker", "index"), [("main", 0), ("master", 0), ("f0", 0), ("f3", 3), ("gw11", 11)]
)
def test_valkey_worker_index(worker: str, index: int) -> None:
    assert valkey.worker_index(worker) == index


def test_valkey_with_database_keeps_credentials() -> None:
    assert valkey.with_database("redis://:pw@h:6379", 3) == "redis://:pw@h:6379/3"
    assert valkey.with_database("redis://h:1/0", 5) == "redis://h:1/5"


def test_redis_recipe_differs_only_in_image_and_binary() -> None:
    assert valkey.REDIS.command[0] == "redis-server"
    assert valkey.REDIS.command[1:] == valkey.VALKEY.command[1:]
    assert "--databases" in valkey.VALKEY.command


def test_bind_mount_body_is_absolute_and_read_only_by_default() -> None:
    spec = Container(
        image="x", mounts=(Bind("certs", "/auth"), Bind("/srv/w", "/w", read_only=False))
    )
    mounts = lifecycle.container_create_body(spec, {}, "127.0.0.1")["HostConfig"]["Mounts"]
    assert mounts[0]["Type"] == "bind"
    assert mounts[0]["Source"].startswith("/")
    assert mounts[0]["Source"].endswith("/certs")
    assert mounts[0]["ReadOnly"] is True
    assert mounts[1] == {"Type": "bind", "Source": "/srv/w", "Target": "/w", "ReadOnly": False}


def test_unique_gives_each_call_its_own_name() -> None:
    first, second = Network.unique("app"), Network.unique("app")
    assert first.name.startswith("app-")
    assert first.name != second.name
    assert Volume.unique("data").name.startswith("data-")
    assert Volume.unique("data") != Volume.unique("data")  # (#9)


def test_start_volume_refuses_a_name_another_run_created_first(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Two workers ask at once: both see no volume, and Docker gives the second create the
    # first worker's volume back, with the first worker's labels.
    other = {**lifecycle.run_labels(), lifecycle.LABEL_PID: "1"}

    def handler(method: str, path: str) -> dict[str, object]:
        if method == "GET":
            raise errors.NotFound(404, "no such volume")
        return {"Name": "shared", "Labels": other}

    fake = use_fake_engine(monkeypatch, handler)
    with pytest.raises(errors.Conflict, match="shared"):
        lifecycle.start(Volume("shared"))
    assert ("DELETE", "/volumes/shared") not in fake.calls


def test_start_volume_creates_a_name_that_is_free(monkeypatch: pytest.MonkeyPatch) -> None:
    def handler(method: str, path: str) -> dict[str, object]:
        if method == "GET":
            raise errors.NotFound(404, "no such volume")
        return {"Name": "free", "Labels": lifecycle.run_labels()}

    fake = use_fake_engine(monkeypatch, handler)
    assert lifecycle.start(Volume("free")).spec == Volume("free")
    assert fake.calls == [("GET", "/volumes/free"), ("POST", "/volumes/create")]


def test_server_args_are_added_after_the_defaults() -> None:
    service = postgres.with_server_args(postgres.POSTGRES, "-c max_locks_per_transaction=256")
    assert service.command == (*postgres.POSTGRES.command, "-c", "max_locks_per_transaction=256")
    assert service.image == postgres.POSTGRES.image  # (#17)


def test_server_args_split_like_a_shell_line() -> None:
    service = postgres.with_server_args(
        postgres.POSTGRES, "-c 'application_name=a b' -c work_mem=8MB"
    )
    assert service.command[len(postgres.POSTGRES.command) :] == (
        "-c",
        "application_name=a b",
        "-c",
        "work_mem=8MB",
    )


@pytest.mark.parametrize("args", ["", "   "])
def test_blank_server_args_change_nothing(args: str) -> None:
    assert postgres.with_server_args(postgres.POSTGRES, args) == postgres.POSTGRES


def test_server_args_with_an_open_quote_raise_servex_error() -> None:
    with pytest.raises(errors.ServexError, match="SERVEX_POSTGRES_ARGS"):
        postgres.with_server_args(postgres.POSTGRES, "-c 'work_mem=8MB")


def test_postgres_settings_become_c_flags() -> None:
    service = postgres.with_settings(
        postgres.POSTGRES, {"max_locks_per_transaction": 256, "fsync": True, "work_mem": "8MB"}
    )
    extra = service.command[len(postgres.POSTGRES.command) :]
    assert extra == ("-c", "max_locks_per_transaction=256", "-c", "fsync=on", "-c", "work_mem=8MB")


def test_valkey_settings_become_flags() -> None:
    service = valkey.with_settings(valkey.VALKEY, {"maxmemory": "64mb", "appendonly": True})
    extra = service.command[len(valkey.VALKEY.command) :]
    assert extra == ("--maxmemory", "64mb", "--appendonly", "yes")


def test_empty_settings_change_nothing() -> None:
    assert postgres.with_settings(postgres.POSTGRES, {}) == postgres.POSTGRES
    assert valkey.with_settings(valkey.VALKEY, {}) == valkey.VALKEY
