import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest

from contracts.api.production import Control, Preview, Recipe
from workbench.access import Conflict, Missing
from workbench.benchmarks.production import catalog
from workbench.execution.interaction import Channel
from workers.benchmarks.capture import commands

PICTURE = Preview(
    attempt="live",
    recording_seconds=120,
    phase="preview",
    steps=0,
    sequence=0,
    limit=2,
    jpeg="/9j/2Q==",
)


def key(kind="start", sequence=1, **extra):
    return Control.model_validate(
        dict(attempt="live", sequence=sequence, expires_ms=time.time_ns() // 10**6 + 900, kind=kind)
        | extra
    )


def test_closed_catalog_and_parent_rules():
    assert all(opt["reason"] and not opt["recipe"] for opt in catalog(None))
    base = dict(
        schema_version="production/1",
        benchmark="libero",
        revision="f" * 40,
        seed=0,
        split="train",
        task="test",
        limit=10,
    )
    for fault in (
        dict(split="eval"),
        dict(limit=1201),
        dict(benchmark="robotwin", seed=2),
        dict(benchmark="robodojo"),
        dict(benchmark="robocasa"),
        dict(parent="fake"),
    ):
        with pytest.raises(ValueError):
            Recipe.model_validate(base | fault)
    assert (
        Recipe.model_validate(
            base | dict(benchmark="robocasa", parent="real", template="native")
        ).parent
        == "real"
    )


def test_no_replay_on_slow_client_and_no_pending_queue():
    channel = Channel()
    with pytest.raises(Missing):
        channel.read()
    channel.exchange(PICTURE, wait=0)
    with ThreadPoolExecutor(max_workers=1) as pool:
        start = key()
        pending = pool.submit(channel.send, start, timeout=0.1)
        assert channel.exchange(PICTURE) == {"command": start}
        with pytest.raises(Conflict):
            pending.result()
        with pytest.raises(Conflict):
            channel.send(start)
        with pytest.raises(Conflict):
            channel.exchange(PICTURE, wait=0)
        ack = PICTURE.model_copy(update={"phase": "recording", "sequence": 1})
        channel.exchange(ack, wait=0)
        assert channel.read() == ack
        with pytest.raises(Conflict):
            channel.send(start)
        with pytest.raises(Conflict):
            channel.send(key("finish", 2))
        step = key("step", 2, action=(0.0,) * 7)
        sent = pool.submit(channel.send, step)
        assert channel.exchange(ack, "maintenance") == {"command": step}
        end = ack.model_copy(update={"steps": 1, "sequence": 2, "phase": "sealed"})
        assert channel.exchange(end, "maintenance") == {}
        assert sent.result() == end
        with pytest.raises(Conflict):
            channel.send(key("finish", 3))


def test_reject_invalid_frames_expired_wrong_instance_and_lost_api():
    c = Channel()
    for extra in ({"jpeg": "abcd"}, {"steps": 1}, {"sequence": 2, "phase": "recording"}):
        with pytest.raises(Conflict):
            c.exchange(PICTURE.model_copy(update=extra), wait=0)
    assert c.exchange(PICTURE, "priority") == {"yielding": "priority"}
    for cmd in (
        key(attempt="old"),
        key(expires_ms=1),
        key(sequence=3),
        key("step", action=(0.0,) * 7),
    ):
        with pytest.raises(Conflict):
            c.send(cmd)
    with pytest.raises(Conflict):
        c.send(key(), timeout=0)
    assert c.exchange(PICTURE, wait=0) == {}


@pytest.fixture
def stream(monkeypatch):
    monkeypatch.setitem(sys.modules, "cv2", SimpleNamespace(imencode=lambda *_: (True, b"jpeg")))
    image = type("Image", (), {"__getitem__": lambda self, index: None})()

    def create(exchange, clock=time.monotonic):
        return commands(dict(attempt_id="live"), exchange, image, 2, 120, clock=clock)

    return create, image


def test_recording_freezes_reconnects_and_yields_at_boundary(stream):
    create, image = stream
    frames = []
    reply = iter([key(), None, key("step", 2, action=(0.0,) * 7), None, key("finish", 3)])

    def send(frame):
        frames.append((frame["sequence"], frame["steps"], frame["phase"]))
        if frame["phase"] == "sealed":
            return {}
        cmd = next(reply)
        return {
            "yielding": "maintenance" if frame["sequence"] else None,
            "command": cmd and cmd.model_dump(mode="json"),
        }

    session = create(send)
    assert next(session) == [0] * 7
    with pytest.raises(StopIteration):
        session.send((image, False))
    assert frames == [
        (0, 0, "preview"),
        (1, 0, "recording"),
        (1, 0, "recording"),
        (2, 1, "recording"),
        (2, 1, "recording"),
        (3, 1, "sealed"),
    ]
    assert list(create(lambda _: {"yielding": "priority"})) == []


def test_idle_and_disconnect_never_seal(stream):
    create, _ = stream
    with pytest.raises(TimeoutError, match="idle"):
        next(create(lambda _: {}, iter([0, 300]).__next__))
    with pytest.raises(TimeoutError, match="disconnected"):
        next(create(lambda _: {"command": key().model_dump()}, iter([0, 1, 1, 6]).__next__))
    with pytest.raises(ValueError, match="stale"):
        next(create(lambda _: {"command": key(expires_ms=1).model_dump()}))


def test_recording_time_is_bounded_even_when_steps_are_slow(stream):
    create, image = stream
    now = 0
    sent = iter([key(), key("step", 2, action=(0.0,) * 7)])

    def exchange(frame):
        if frame["phase"] == "sealed":
            assert frame["steps"] == 1 and frame["sequence"] == 2
            return {}
        return {"command": next(sent).model_dump(mode="json")}

    session = create(exchange, lambda: now)
    assert next(session) == [0] * 7
    now = 120
    with pytest.raises(StopIteration) as end:
        session.send((image, False))
    assert end.value.value == "time_limit"


def test_parent_record_and_native_source_must_match(tmp_path):
    from contracts import Version
    from contracts.api import Manifest
    from contracts.api.production import TrainingParent
    from contracts.api.trial import Inputs, Production
    from contracts.artifacts import Member
    from contracts.execution import Camera
    from workbench.benchmarks import libero, production
    from workbench.benchmarks.protocols import required_protocols

    recipe = Recipe(
        schema_version="production/1",
        benchmark="robocasa",
        task="PickPlaceCounterToSink",
        revision=required_protocols()["RoboCasa365"]["source"],
        seed=7,
        split="train",
        limit=99,
        parent="demo-7",
        template="PnPCounterToSink",
    )
    root = tmp_path / "robocasa"
    root.mkdir()
    (root / "source.hdf5").write_bytes(b"test")
    source = Member.measure(tmp_path, "robocasa/source.hdf5")
    record = TrainingParent(
        trajectory_id="demo-7", task=recipe.task, split="train", sha256=source.sha256
    )
    (root / "parent.json").write_bytes(record.canonical_bytes())
    inputs = Inputs(
        project="p",
        node="n",
        namespace="lab",
        account="actor",
        code="0" * 64,
        images={role: "lab/role@sha256:" + "a" * 64 for role in ("benchmark", "data")},
        files=Manifest(members=(Member.measure(tmp_path, "robocasa/parent.json"), source)),
    )
    versions = {
        k: Version(version_id=k, sha256=source.sha256)
        for k in ("initial", "environment", "task", "data", "benchmark")
    }
    versions["protocol"] = Version(version_id="recipe", sha256=recipe.digest())

    def channels(count):
        return tuple(
            libero.layout().state[0].model_copy(update={"name": "test-" + str(i)})
            for i in range(count)
        )

    layout = libero.layout().model_copy(
        update=dict(
            state=channels(16),
            actions=channels(12),
            cameras=tuple(Camera(name="view" + str(i), height=32, width=32) for i in range(3)),
        )
    )
    bound = production.bind(recipe, inputs, versions, layout, "test")
    assert bound.request.config.action_source == "script"
    for index in (0, 1):
        changed = bound.model_dump(mode="json")
        changed["inputs"]["files"]["members"][index]["sha256"] = "1" * 64
        with pytest.raises(ValueError):
            Production.model_validate_json(json.dumps(changed))
