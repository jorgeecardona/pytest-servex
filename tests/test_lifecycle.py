"""Lifecycle against real Docker: networks, volumes, containers, and the errors."""

from __future__ import annotations

import time
import uuid
from pathlib import Path

import pytest

from pytest_servex import (
    Bind,
    Conflict,
    Container,
    DockerUnavailable,
    ImageNotFound,
    Mount,
    Network,
    NotReady,
    Tmpfs,
    Volume,
    http_ready,
    lifecycle,
    log_ready,
    logs,
    refresh,
    running,
    start,
)
from pytest_servex._engine import DockerHost, Engine
from pytest_servex.spec import RunningContainer
from tests.docker_available import needs_docker


def _name(kind: str) -> str:
    return f"servex_test_{kind}_{uuid.uuid4().hex[:8]}"


@needs_docker
def test_network_volume_and_container_flow() -> None:
    net = Network(_name("net"))
    vol = Volume(_name("vol"))
    box = Container(
        image="alpine:3",
        command=("sleep", "300"),
        mounts=(Mount(vol, "/data"), Tmpfs("/scratch")),
        networks=(net,),
        alias="box",
    )
    with running(net) as started_net, running(vol), running(box) as started:
        with Engine() as engine:
            info = engine.call("GET", f"/containers/{started.id}/json")
        assert info["State"]["Running"]
        assert started_net.id in {
            n["NetworkID"] for n in info["NetworkSettings"]["Networks"].values()
        }
        assert "box" in info["NetworkSettings"]["Networks"][net.name]["Aliases"]
    with Engine() as engine:  # all three are gone, in reverse order, with no Conflict
        for path in (
            f"/containers/{started.id}/json",
            f"/networks/{started_net.id}",
            f"/volumes/{vol.name}",
        ):
            with pytest.raises(LookupError):
                engine.call("GET", path)


@needs_docker
def test_pull_never_raises_image_not_found() -> None:
    missing = Container(image="servex-no-such-image:0", pull="never")
    with pytest.raises(ImageNotFound), running(missing):
        pass


@needs_docker
def test_exited_container_fails_fast_with_logs() -> None:
    def never(_: RunningContainer) -> bool:
        return False

    dying = Container(
        image="alpine:3", command=("sh", "-c", "echo boom-from-container; exit 3"), ready=never
    )
    begin = time.monotonic()
    with pytest.raises(NotReady, match="exited with code 3") as caught, running(dying, timeout=30):
        pass
    assert time.monotonic() - begin < 10  # did not wait for the 30 s timeout
    assert "boom-from-container" in caught.value.logs
    assert isinstance(caught.value, TimeoutError)


def test_missing_socket_raises_docker_unavailable() -> None:
    nowhere = DockerHost("unix", "/nonexistent/docker.sock", 0, "127.0.0.1")
    with pytest.raises(DockerUnavailable), Engine(nowhere) as engine:
        engine.call("GET", "/_ping")


@needs_docker
def test_bind_mount_and_log_ready(tmp_path: Path) -> None:
    (tmp_path / "hello.txt").write_text("from-the-host\n")
    reader = Container(
        image="alpine:3",
        command=("sh", "-c", "cat /data/hello.txt; echo up; echo up; sleep 300"),
        mounts=(Bind(str(tmp_path), "/data"),),
        ready=log_ready("^up$", times=2),
    )
    with running(reader, timeout=30) as started:
        assert "from-the-host" in logs(started)


@needs_docker
def test_http_ready() -> None:
    web = Container(
        image="alpine:3",
        command=(
            "sh",
            "-c",
            "while true; do printf 'HTTP/1.0 404 Not Found\\r\\n\\r\\n' | nc -l -p 8080; done",
        ),
        ports=(8080,),
        ready=http_ready(8080),  # a 404 still means the server is up
    )
    with running(web, timeout=30) as started:
        assert started.endpoint(8080).port > 0


@needs_docker
def test_refresh_follows_the_port_after_a_restart() -> None:
    box = Container(image="alpine:3", ports=(8080,), command=("sleep", "300"))
    with running(box, timeout=30) as started, Engine() as engine:
        engine.call("POST", f"/containers/{started.id}/restart", query={"t": "0"})
        info = engine.call("GET", f"/containers/{started.id}/json")
        live = int(info["NetworkSettings"]["Ports"]["8080/tcp"][0]["HostPort"])
        current = refresh(started)
        assert current.endpoint(8080).port == live
        assert (current.id, current.spec) == (started.id, started.spec)


@needs_docker
def test_start_refuses_a_volume_that_exists_already() -> None:
    name = _name("vol")
    with Engine() as engine:
        engine.call("POST", "/volumes/create", body={"Name": name})  # the user's own volume
    try:
        with pytest.raises(Conflict, match=name):
            start(Volume(name))
        with Engine() as engine:
            assert engine.call("GET", f"/volumes/{name}")["Name"] == name  # still there (#9)
    finally:
        with Engine() as engine:
            engine.call("DELETE", f"/volumes/{name}")


@needs_docker
def test_start_refuses_a_network_name_that_exists_already() -> None:
    net = Network(_name("net"))
    with running(net), pytest.raises(Conflict):
        start(net)


@needs_docker
def test_image_prefix_starts_the_container_from_the_prefixed_name(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # No registry is needed: alpine:3 gets a second local name that starts with the prefix,
    # so a container that starts proves Docker was asked for that name (#27).
    prefix = f"localhost:5000/{_name('mirror')}"
    lifecycle.image_env("alpine:3")  # pulls it when it is not local
    with Engine() as engine:
        engine.call("POST", "/images/alpine:3/tag", query={"repo": f"{prefix}/alpine", "tag": "3"})
    monkeypatch.setenv(lifecycle.ENV_IMAGE_PREFIX, prefix + "/")
    try:
        with running(Container(image="alpine:3", command=("sleep", "300"))) as started:
            with Engine() as engine:
                info = engine.call("GET", f"/containers/{started.id}/json")
            assert info["Config"]["Image"] == f"{prefix}/alpine:3"
            assert started.spec.image == "alpine:3"
    finally:
        with Engine() as engine:
            engine.call("DELETE", f"/images/{prefix}/alpine:3")  # removes the name only


@needs_docker
def test_docker_lists_a_container_with_its_created_time_in_seconds() -> None:
    # SERVEX_MAX_AGE compares this field with time.time(), so the test reads what a real
    # daemon answers. It removes nothing: other runs may share this Docker (#25).
    with running(Container(image="alpine:3", command=("sleep", "300"))) as started:
        with Engine() as engine:
            listed = engine.call(
                "GET", "/containers/json", query={"filters": f'{{"id": ["{started.id}"]}}'}
            )
        created = listed[0]["Created"]
        assert isinstance(created, int)
        assert abs(time.time() - created) < 120
        mine = lifecycle.run_labels()
        assert lifecycle.is_live_here(
            listed[0]["Labels"],
            mine[lifecycle.LABEL_HOST],
            mine[lifecycle.LABEL_PIDNS],
            pid_alive=True,
        )
