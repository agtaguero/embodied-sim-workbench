import json

import numpy as np
import pytest
from PIL import Image

from contracts.api import Manifest
from contracts.trajectory import Sidecar
from workbench.benchmarks.libero import layout
from workers.data.libero import build


@pytest.mark.parametrize("keep", [False, True])
def test_live_conversion_and_retention(tmp_path, task, keep):
    config = task.config.model_copy(update={"layout": layout()})
    task = task.model_copy(
        update={
            "config": config,
            "binding": task.binding.model_copy(update={"config_sha256": config.digest()}),
        }
    )
    first = config.work[0].work_id
    for i, item in enumerate(config.work):
        (tmp_path / (item.work_id + ".json")).write_text(
            json.dumps(
                dict(work_id=item.work_id, episode=i, steps=2, success=not i, engine_done=False)
            )
        )
        (tmp_path / (item.work_id + ".mp4")).write_bytes(b"preview")
    if keep:
        np.savez(tmp_path / (first + ".npz"), ns=np.arange(3) * 50_000_000, actions=np.ones((2, 7)))
        for j in range(3):
            frame = np.full((256, 256, 3), j, dtype=np.uint8)
            np.savez(
                tmp_path / f"frame-0-{j}.npz",
                state=np.arange(8) + 0.25,
                image=frame,
                wrist_image=255 - frame,
            )
    batch = build(tmp_path, task, [first] if keep else [], "batch")
    manifest = Manifest.from_batch(batch)
    for result in batch.results:
        assert result.source.version == manifest.version("batch")
        assert result.source.member in batch.attachments
    selected, default = batch.results
    assert default.trajectory is None and default.termination == "truncated"
    assert selected.termination == "terminated"
    if keep:
        ref = selected.trajectory
        sidecar = Sidecar.model_validate_json(ref.sidecar.verify(tmp_path).read_bytes())
        with Image.open(sidecar.terminal.images[0].verify(tmp_path)) as image:
            assert image.getpixel((0, 0)) == (2, 2, 2)
        assert len(manifest.members) == 13 and sidecar.terminal.relative_ns == 100_000_000
    else:
        assert not selected.trajectory and len(manifest.members) == 4
        assert not (tmp_path / "lerobot").exists()


@pytest.mark.parametrize("scheduled", [False, True])
def test_policy_commits_after_rollout_or_once_at_the_batch_boundary(
    tmp_path, task, monkeypatch, scheduled
):
    import socket
    import sys
    from types import SimpleNamespace

    import msgpack

    from workers.common import session
    from workers.policies import pi05

    monkeypatch.setitem(sys.modules, "openpi_client", SimpleNamespace(msgpack_numpy=msgpack))
    monkeypatch.delenv("WORK_INDEX", raising=False)
    monkeypatch.setenv("POD_UID", "bound")
    monkeypatch.setattr(pi05, "Path", lambda path: tmp_path)
    committed = []
    monkeypatch.setattr(pi05, "convert", committed.append)
    position = int(scheduled)
    if scheduled:
        monkeypatch.setenv("WORK_INDEX", "1")
        (tmp_path / "bound").mkdir()
    left, right = socket.socketpair()
    with left, right:
        left.settimeout(2)
        right.settimeout(2)
        for item in task.config.work[position:]:
            cursor = dict(work_id=item.work_id, reset_id="reset-" + item.work_id, step=0)
            payload = msgpack.packb({"prompt": item.instruction})
            msg = dict(
                schema_version="execution/1",
                kind="observation",
                binding=task.binding.model_dump(),
                cursor=cursor,
                payload_sha256=session.digest(payload),
            )
            session.send(left, session.canonical(msg))
            session.send(left, payload)
            if scheduled:
                (tmp_path / "bound" / (item.work_id + ".json")).write_text(
                    json.dumps(dict(steps=1, reset_id=cursor["reset_id"]))
                )
        session.send(left, b"batch 1 1" if scheduled else b"finish")
        session.send(left, b"stop")
        pi05.serve(
            right,
            task.model_dump(mode="json"),
            lambda obs, **kw: np.zeros((10, 7)),
        )
        for item in task.config.work[position:]:
            assert json.loads(session.receive(left))["cursor"]["work_id"] == item.work_id
        assert session.receive(left) == b"committed"
        assert committed == [{"BATCH_INDEX": "1"} if scheduled else {}]
