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
