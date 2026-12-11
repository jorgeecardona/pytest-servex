"""Start and stop networks, volumes, and containers: ``start``, ``stop``, ``running``.

Starting a container costs three API requests on one connection (create, start,
inspect), plus a streamed pull the first time an image is missing. Every object carries
labels with the run's pid, pid namespace and host, so ``remove_stale`` can delete what a
killed run left.

Under pytest-xdist the workers share one container. It carries the controller's pid and a
run label, so the controller can remove it with ``remove_run`` (#19).
"""

from __future__ import annotations

import contextlib
import json
import os
import re
import socket
import time
from collections.abc import Generator
from contextlib import AbstractContextManager, contextmanager
from dataclasses import replace
from pathlib import Path
from typing import Any, overload

from pytest_servex._engine import Engine, demux_logs
from pytest_servex.errors import (
    Conflict,
    DockerError,
    ImageNotFound,
    NotFound,
    NotReady,
    ServexError,
)
from pytest_servex.spec import (
    Bind,
    Container,
    Mount,
    Network,
    RunningContainer,
    RunningNetwork,
    RunningVolume,
    Tmpfs,
    Volume,
)

LABEL = "pytest-servex"
LABEL_PID = "pytest-servex.pid"
LABEL_HOST = "pytest-servex.host"
LABEL_PIDNS = "pytest-servex.pidns"
LABEL_RUN = "pytest-servex.run"

ENV_IMAGE_PREFIX = "SERVEX_IMAGE_PREFIX"
ENV_MAX_AGE = "SERVEX_MAX_AGE"

_DURATION = re.compile(r"(\d+(?:\.\d+)?)\s*([smhd]?)")
_UNIT_SECONDS = {"": 1, "s": 1, "m": 60, "h": 3600, "d": 86400}

type Spec = Network | Volume | Container
type Running = RunningNetwork | RunningVolume | RunningContainer


def pid_namespace() -> str:
    """Return this process's pid namespace, for example ``pid:[4026531836]``.

    Returns ``""`` where ``/proc/self/ns/pid`` cannot be read (macOS, Windows).
    """
    try:
        return str(Path("/proc/self/ns/pid").readlink())
    except OSError:
        return ""


def run_labels() -> dict[str, str]:
    """Return the labels that tie an object to this process, in its pid namespace, on this host."""
    return {
        LABEL: "1",
        LABEL_PID: str(os.getpid()),
        LABEL_HOST: socket.gethostname(),
        LABEL_PIDNS: pid_namespace(),
    }


def shared_labels(run_id: str, owner_pid: int) -> dict[str, str]:
    """Return the labels of an object that every pytest-xdist worker of one run shares.

    The pid is the controller's, not the worker's. A worker can die while the run goes on,
    and ``remove_stale`` of another run must not remove the container then. ``LABEL_RUN``
    is what ``remove_run`` filters on (#19).
    """
    return {**run_labels(), LABEL_PID: str(owner_pid), LABEL_RUN: run_id}


def is_stale(labels: dict[str, str], host: str, namespace: str, *, pid_alive: bool) -> bool:
    """Return True if a labelled object belongs to a run that died in this pid namespace.

    The object must carry this ``host`` and this pid ``namespace``. A pid says nothing
    about a process on another host or in another pid namespace, so those objects are
    never stale here. Two containers with the same host name on one Docker socket are
    such a case (#11). An object with no namespace label counts only when ``namespace``
    is ``""``.
    """
    same_place = labels.get(LABEL_HOST) == host and labels.get(LABEL_PIDNS, "") == namespace
    return same_place and not pid_alive


def parse_duration(text: str) -> float:
    """Return the seconds in ``text``: a number, with an optional unit ``s``, ``m``, ``h`` or ``d``.

    ``90`` and ``90s`` give 90, ``30m`` gives 1800, ``2h`` gives 7200, ``1.5h`` gives 5400 and
    ``1d`` gives 86400. Uppercase units and spaces around the text are accepted. One number
    only: ``1h30m`` is refused (#25).

    Raises:
        ServexError: ``text`` is not such a duration, or it is 0.
    """
    found = _DURATION.fullmatch(text.strip().lower())
    seconds = float(found.group(1)) * _UNIT_SECONDS[found.group(2)] if found else 0.0
    if seconds <= 0:
        raise ServexError(
            f"not a duration: {text!r} (use seconds, or a number with s, m, h or d: 90, 30m, 2h)"
        )
    return seconds


def max_age_from_env() -> float | None:
    """Return ``SERVEX_MAX_AGE`` in seconds, or None when it is not set or empty.

    Raises:
        ServexError: The value is not a duration (see ``parse_duration``).
    """
    text = os.environ.get(ENV_MAX_AGE, "").strip()
    if not text:
        return None
    try:
        return parse_duration(text)
    except ServexError as err:
        raise ServexError(f"{ENV_MAX_AGE} is {err}") from err


def is_live_here(labels: dict[str, str], host: str, namespace: str, *, pid_alive: bool) -> bool:
    """Return True if a labelled object belongs to a live run on this host and pid namespace.

    That is this run, its pytest-parallex controller, or another run on this machine. An
    object of another ``host`` or pid ``namespace`` is never live here: its pid cannot be
    checked from this process (#25).
    """
    same_place = labels.get(LABEL_HOST) == host and labels.get(LABEL_PIDNS, "") == namespace
    return same_place and pid_alive


def is_expired(age: float, max_age: float | None, *, live_here: bool) -> bool:
    """Return True if a container of ``age`` seconds is older than ``max_age`` and may be removed.

    Always False when ``max_age`` is None, and always False for a container of a live run
    here (see ``is_live_here``), whatever its age (#25).
    """
    return max_age is not None and age > max_age and not live_here


def container_create_body(
    spec: Container, labels: dict[str, str], publish_ip: str
) -> dict[str, Any]:
    """Return the JSON body of ``POST /containers/create`` for ``spec``.

    Only the first network is joined at create time (API 1.41 allows one); ``start``
    connects the others before the container starts.
    """
    host_config: dict[str, Any] = {
        "PortBindings": {f"{p}/tcp": [{"HostIp": publish_ip, "HostPort": ""}] for p in spec.ports},
        "Tmpfs": {m.target: m.options for m in spec.mounts if isinstance(m, Tmpfs)},
        "Mounts": [_mount_body(m) for m in spec.mounts if isinstance(m, Mount | Bind)],
    }
    body: dict[str, Any] = {
        "Image": spec.image,
        "Env": [f"{k}={v}" for k, v in spec.env.items()],
        "Labels": labels,
        "ExposedPorts": {f"{p}/tcp": {} for p in spec.ports},
        "HostConfig": host_config,
    }
    if spec.command:
        body["Cmd"] = list(spec.command)
    if spec.entrypoint:
        body["Entrypoint"] = list(spec.entrypoint)
    if spec.user:
        body["User"] = spec.user
    if spec.working_dir:
        body["WorkingDir"] = spec.working_dir
    if spec.memory is not None:
        host_config["Memory"] = spec.memory
    if spec.shm_size is not None:
        host_config["ShmSize"] = spec.shm_size
    host_config.update(spec.host_config)
    if spec.networks:
        first = spec.networks[0].name
        host_config["NetworkMode"] = first
        body["NetworkingConfig"] = {"EndpointsConfig": {first: _endpoint_config(spec)}}
    return body


def _mount_body(mount: Mount | Bind) -> dict[str, Any]:
    if isinstance(mount, Mount):
        return {"Type": "volume", "Source": mount.volume.name, "Target": mount.target}
    return {
        "Type": "bind",
        "Source": str(Path(mount.source).resolve()),
        "Target": mount.target,
        "ReadOnly": mount.read_only,
    }


def _endpoint_config(spec: Container) -> dict[str, Any]:
    return {"Aliases": [spec.alias]} if spec.alias else {}


def split_image(image: str) -> tuple[str, str]:
    """Split ``repo[:tag]`` into repo and tag (default ``latest``). A registry port is not a tag."""
    repo, sep, tag = image.rpartition(":")
    if not sep or "/" in tag:
        return image, "latest"
    return repo, tag


def has_registry_host(image: str) -> bool:
    """True when the image name starts with a registry host (``ghcr.io/a/b``).

    Docker's own rule: the part before the first ``/`` is a host when it has a ``.`` or a
    ``:``, or is ``localhost``. A name with no ``/`` has no host, also with a tag or a
    digest (``postgres:17``, ``postgres@sha256:...``). ``library/postgres`` and
    ``myorg/api`` have none either: Docker reads them as Docker Hub names (#27).
    """
    first, slash, _ = image.partition("/")
    return bool(slash) and ("." in first or ":" in first or first == "localhost")


def with_image_prefix(image: str, prefix: str) -> str:
    """Return ``image`` with ``prefix`` and a ``/`` in front, for a registry mirror.

    ``postgres:17`` with the prefix ``mirror.example/hub`` gives
    ``mirror.example/hub/postgres:17``. Nothing else is changed: no ``library/`` is added.
    The image is returned as it is when it names a registry host (see
    ``has_registry_host``) or when ``prefix`` is empty. A ``/`` at the end of ``prefix`` and
    spaces around it are dropped (#27).
    """
    prefix = prefix.strip().rstrip("/")
    if not prefix or has_registry_host(image):
        return image
    return f"{prefix}/{image}"


def mirrored(image: str) -> str:
    """Return the image name Docker is asked for: ``image`` with ``SERVEX_IMAGE_PREFIX`` applied.

    The variable is read on every call. Pass the name from the spec, never a name that
    already has the prefix (#27).
    """
    return with_image_prefix(image, os.environ.get(ENV_IMAGE_PREFIX, ""))


def _pull(engine: Engine, image: str) -> None:
    repo, tag = split_image(image)
    try:
        for _ in engine.stream_json(
            "POST", "/images/create", query={"fromImage": repo, "tag": tag}
        ):
            pass  # progress lines are read and dropped one by one
    except DockerError as err:
        raise ImageNotFound(err.status, f"pull of {image} failed: {err.message}") from err


def image_env(image: str) -> tuple[str, ...]:
    """Return the environment in the image's config, as ``NAME=value`` strings.

    An image that is not local is pulled first. ``SERVEX_IMAGE_PREFIX`` applies to the
    name (#27).

    Raises:
        ImageNotFound: The image is not local and the pull failed.
    """
    image = mirrored(image)
    path = f"/images/{image}/json"
    with Engine() as engine:
        try:
            info: dict[str, Any] = engine.call("GET", path)
        except NotFound:
            _pull(engine, image)
            info = engine.call("GET", path)
    config: dict[str, Any] = info.get("Config") or {}
    env: list[str] = config.get("Env") or []
    return tuple(env)


def _create_container(engine: Engine, spec: Container, labels: dict[str, str]) -> str:
    publish_ip = "127.0.0.1" if engine.host.kind == "unix" else ""
    # The spec keeps the name the user wrote. Only the requests carry the mirror's name.
    image = mirrored(spec.image)
    body = container_create_body(replace(spec, image=image), labels, publish_ip)
    if spec.pull == "always":
        _pull(engine, image)
    try:
        created = engine.call("POST", "/containers/create", body=body)
    except NotFound as err:
        if spec.pull != "missing":
            raise ImageNotFound(err.status, f"{image} is not local and pull={spec.pull!r}") from err
        _pull(engine, image)
        created = engine.call("POST", "/containers/create", body=body)
    return str(created["Id"])


def _inspect(engine: Engine, container_id: str, spec: Container) -> RunningContainer:
    """Read the container's current published ports from Docker."""
    info = engine.call("GET", f"/containers/{container_id}/json")
    bound: dict[str, list[dict[str, str]]] = info["NetworkSettings"]["Ports"] or {}
    ports = tuple(sorted((p, int(bound[f"{p}/tcp"][0]["HostPort"])) for p in spec.ports))
    return RunningContainer(
        id=container_id, spec=spec, host=engine.host.published_host, ports=ports
    )


def refresh(started: RunningContainer) -> RunningContainer:
    """Return ``started`` with the ports Docker publishes now.

    A restart gives the container new host ports, and ``started`` keeps the old ones. Call
    this after a restart, then use ``endpoint`` on the result.

    Raises:
        NotFound: The container is gone.
        KeyError: The container is stopped, so Docker publishes no ports.
    """
    with Engine() as engine:
        return _inspect(engine, started.id, started.spec)


def _start_container(
    engine: Engine, spec: Container, timeout: float, labels: dict[str, str] | None = None
) -> RunningContainer:
    container_id = _create_container(engine, spec, labels or run_labels())
    try:
        for network in spec.networks[1:]:
            engine.call(
                "POST",
                f"/networks/{network.name}/connect",
                body={"Container": container_id, "EndpointConfig": _endpoint_config(spec)},
            )
        engine.call("POST", f"/containers/{container_id}/start")
        started = _inspect(engine, container_id, spec)
        _wait_ready(engine, started, timeout)
    except BaseException:
        _remove_container(engine, container_id)
        raise
    return started


POLL = 0.05  # seconds between ready checks
STATE_EVERY = 20  # ask Docker whether the container still runs every 20 polls (1 s)


def _wait_ready(engine: Engine, started: RunningContainer, timeout: float) -> None:
    """Poll ``ready`` until True. Fail fast if the container exits, instead of waiting."""
    deadline = time.monotonic() + timeout
    polls = 0
    while not started.spec.ready(started):
        polls += 1
        reason = ""
        if time.monotonic() > deadline:
            reason = f"no success after {timeout:g}s"
        elif polls % STATE_EVERY == 0:
            state = engine.call("GET", f"/containers/{started.id}/json")["State"]
            if not state["Running"]:
                reason = f"container exited with code {state['ExitCode']}"
        if reason:
            raw = engine.raw(
                "GET",
                f"/containers/{started.id}/logs",
                query={"stdout": "1", "stderr": "1", "tail": "40"},
            )
            raise NotReady(started.spec.image, reason, demux_logs(raw))
        time.sleep(POLL)


def logs(started: RunningContainer, *, tail: int | None = None) -> str:
    """Return the container's stdout and stderr as text, the last ``tail`` lines if given."""
    query = {"stdout": "1", "stderr": "1", "tail": "all" if tail is None else str(tail)}
    with Engine() as engine:
        return demux_logs(engine.raw("GET", f"/containers/{started.id}/logs", query=query))


def _remove_container(engine: Engine, container_id: str) -> None:
    # v=1 also removes anonymous volumes, so nothing is left on disk.
    with contextlib.suppress(NotFound):
        engine.call("DELETE", f"/containers/{container_id}", query={"force": "1", "v": "1"})


@overload
def start(spec: Network, *, timeout: float = ...) -> RunningNetwork: ...
@overload
def start(spec: Volume, *, timeout: float = ...) -> RunningVolume: ...
@overload
def start(spec: Container, *, timeout: float = ...) -> RunningContainer: ...
def start(spec: Spec, *, timeout: float = 60.0) -> Running:
    """Create ``spec`` in Docker and return what was started.

    A container is started and waited on until ``spec.ready`` is True. Its networks and
    volumes must exist already: start them first.

    Raises:
        NotReady: The container was not ready within ``timeout`` seconds. It is removed
            before raising, and the error carries its last 40 log lines.
        ImageNotFound: The image is missing and ``pull`` is not ``"missing"``, or the pull failed.
        Conflict: A network or volume with that name exists already. An existing volume
            is never taken over, so ``stop`` cannot delete a volume you made yourself (#9).
        DockerUnavailable: The Docker API cannot be reached.
    """
    return _start(spec, timeout)


def _start(spec: Spec, timeout: float) -> Running:
    with Engine() as engine:
        match spec:
            case Network():
                body = {"Name": spec.name, "Driver": "bridge", "Labels": run_labels()}
                created = engine.call("POST", "/networks/create", body=body)
                return RunningNetwork(id=str(created["Id"]), spec=spec)
            case Volume():
                _create_volume(engine, spec)
                return RunningVolume(spec=spec)
            case Container():
                return _start_container(engine, spec, timeout)


def start_shared(
    spec: Container, *, run_id: str, owner_pid: int, timeout: float = 60.0
) -> RunningContainer:
    """Start ``spec`` for every pytest-xdist worker of the run ``run_id``.

    Like ``start``, with the labels of ``shared_labels``. The caller does not stop the
    container: the controller removes it with ``remove_run`` when the run ends (#19).

    Raises:
        NotReady: The container was not ready within ``timeout`` seconds. It is removed
            before raising.
        ImageNotFound: The image is missing and ``pull`` is not ``"missing"``, or the pull failed.
        DockerUnavailable: The Docker API cannot be reached.
    """
    with Engine() as engine:
        return _start_container(engine, spec, timeout, shared_labels(run_id, owner_pid))


def remove_run(run_id: str) -> int:
    """Remove every container that ``start_shared`` started for the run ``run_id``.

    Returns how many containers were found. One that is gone already is fine (#19).

    Raises:
        DockerUnavailable: The Docker API cannot be reached.
    """
    filters = json.dumps({"label": [LABEL, f"{LABEL_RUN}={run_id}"]})
    with Engine() as engine:
        found: list[dict[str, Any]] = engine.call(
            "GET", "/containers/json", query={"all": "1", "filters": filters}
        )
        for item in found:
            _remove_container(engine, str(item["Id"]))
    return len(found)


def _create_volume(engine: Engine, spec: Volume) -> None:
    """Create the volume, or raise ``Conflict`` if the name is taken (#9).

    Docker's create returns an existing volume with no error, and ``stop`` would then
    delete a volume this run does not own.
    """
    taken = Conflict(409, f"a volume named {spec.name} exists already")
    with contextlib.suppress(NotFound):
        engine.call("GET", f"/volumes/{spec.name}")
        raise taken
    labels = run_labels()
    created: dict[str, Any] = engine.call(
        "POST", "/volumes/create", body={"Name": spec.name, "Labels": labels}
    )
    # Another process can create the name between the two requests. Docker then returns
    # that process's volume, with that process's pid label.
    found: dict[str, str] = created.get("Labels") or {}
    if found.get(LABEL_PID, labels[LABEL_PID]) != labels[LABEL_PID]:
        raise taken


def stop(running: Running) -> None:
    """Remove what ``start`` created. Something already gone is fine.

    A container is removed with its anonymous volumes. Stop containers first: a volume
    still in use by a container raises ``Conflict`` (409), and a network still in use
    raises ``DockerError`` with status 403.
    """
    with Engine() as engine:
        match running:
            case RunningContainer():
                _remove_container(engine, running.id)
            case RunningNetwork():
                _delete(engine, f"/networks/{running.id}")
            case RunningVolume():
                _delete(engine, f"/volumes/{running.spec.name}")


def _delete(engine: Engine, path: str) -> None:
    with contextlib.suppress(NotFound):
        engine.call("DELETE", path)


@overload
def running(spec: Network, *, timeout: float = ...) -> AbstractContextManager[RunningNetwork]: ...
@overload
def running(spec: Volume, *, timeout: float = ...) -> AbstractContextManager[RunningVolume]: ...
@overload
def running(
    spec: Container, *, timeout: float = ...
) -> AbstractContextManager[RunningContainer]: ...
def running(spec: Spec, *, timeout: float = 60.0) -> AbstractContextManager[Running]:
    """Start ``spec`` on enter and stop it on exit, even when the block raises.

    Nest them in dependency order and they stop in reverse::

        with running(net), running(pg) as started:
            started.endpoint(5432)
    """
    return _running(spec, timeout)


@contextmanager
def _running(spec: Spec, timeout: float) -> Generator[Running]:
    started = _start(spec, timeout)
    try:
        yield started
    finally:
        stop(started)


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # exists, owned by another user
    return True


def _label_pid_alive(labels: dict[str, str]) -> bool:
    pid = labels.get(LABEL_PID, "")
    return pid.isdigit() and _pid_alive(int(pid))


def _stale(labels: dict[str, str] | None, host: str, namespace: str) -> bool:
    labels = labels or {}
    return is_stale(labels, host, namespace, pid_alive=_label_pid_alive(labels))


def _expired(item: dict[str, Any], host: str, namespace: str, max_age: float | None) -> bool:
    """True if the container in a ``GET /containers/json`` item is older than ``max_age``."""
    created = item.get("Created")  # seconds since 1970, on the daemon's clock
    if not isinstance(created, int | float):
        return False
    labels: dict[str, str] = item.get("Labels") or {}
    live = is_live_here(labels, host, namespace, pid_alive=_label_pid_alive(labels))
    return is_expired(time.time() - created, max_age, live_here=live)


_BUSY_OR_GONE = frozenset({403, 404, 409})


def _remove_stale(engine: Engine, path: str, query: dict[str, str] | None = None) -> int:
    """Delete one stale object. Return 1 if this call removed it, else 0.

    Three answers are not errors here, because another session is removing the same
    killed run (pytest-xdist workers all call ``remove_stale`` at start):

    - 404: the object is gone already.
    - 409: the removal is in progress, or a volume is still in use by a container that
      is being removed.
    - 403: a network still has a container that is being removed.

    A later run removes what is left (#11).
    """
    try:
        engine.call("DELETE", path, query=query)
    except DockerError as err:
        if err.status in _BUSY_OR_GONE:
            return 0
        raise
    return 1


def remove_stale(*, max_age: float | None = None) -> int:
    """Remove the containers, networks, and volumes of killed runs on this host.

    A normal run removes its own objects. A run killed with SIGKILL cannot, so the next
    run does it here. This replaces the Ryuk container testcontainers runs alongside each
    session. Returns how many objects this call removed.

    Only objects labelled with this host name and this pid namespace are checked, so a
    live run in another container is never touched. Several sessions can call this at
    once: an object that another session is removing is skipped (#11).

    With a maximum age, labelled containers older than that are removed too, from any host
    name and pid namespace. That is for a CI runner with a mounted Docker socket, where
    every job has a new host name. It is off by default, because it also removes the
    container of a live run of another job that is older than the age. A container of a
    live run on this host and pid namespace is never removed: see ``is_live_here``. Networks
    and volumes are not removed by age. The age is read on the Docker daemon's clock
    against this machine's clock (#25).

    Args:
        max_age: The maximum age in seconds. None reads ``SERVEX_MAX_AGE`` (``2h``, ``30m``,
            ``90``), and no variable means no removal by age.

    Raises:
        ServexError: ``SERVEX_MAX_AGE`` is not a duration.
    """
    if max_age is None:
        max_age = max_age_from_env()
    host = socket.gethostname()
    namespace = pid_namespace()
    filters = {"filters": f'{{"label": ["{LABEL}"]}}'}
    removed = 0
    with Engine() as engine:
        containers: list[dict[str, Any]] = engine.call(
            "GET", "/containers/json", query={"all": "1", **filters}
        )
        for item in containers:
            if _stale(item.get("Labels"), host, namespace) or _expired(
                item, host, namespace, max_age
            ):
                # v=1 also removes anonymous volumes, as in _remove_container.
                removed += _remove_stale(
                    engine, f"/containers/{item['Id']}", {"force": "1", "v": "1"}
                )
        networks: list[dict[str, Any]] = engine.call("GET", "/networks", query=filters)
        for item in networks:
            if _stale(item.get("Labels"), host, namespace):
                removed += _remove_stale(engine, f"/networks/{item['Id']}")
        volumes: list[dict[str, Any]] = (
            engine.call("GET", "/volumes", query=filters)["Volumes"] or []
        )
        for item in volumes:
            if _stale(item.get("Labels"), host, namespace):
                removed += _remove_stale(engine, f"/volumes/{item['Name']}")
    return removed
