"""Exercise the two native file layouts independently of the simulation engines."""

import json
from contextlib import nullcontext
from hashlib import sha256

import numpy as np
import pytest

from contracts import Version
from contracts.api import Manifest
from contracts.api.production import Recipe
from contracts.execution import Participant
from contracts.trajectory import Sidecar
from workbench.benchmarks.libero import layout
from workers.benchmarks import generate
from workers.common.session import canonical
from workers.data.production import convert


def test_expert_uses_pre_state_next_target_and_native_image_channels():
    states = np.arange(4 * 14).reshape(4, 14)
    frames = {"additional_info/frequency": np.asarray(15)}
    for i, name in enumerate(("state", "action")):
        frames[name] = dict(
            zip(generate.JOINTS, np.split(states[i : i + 3], [6, 7, 13], axis=1), strict=True)
        )
    frames["vision"] = {
        cam: {"colors": [(k, t) for t in range(3)]} for k, cam in enumerate(generate.TWIN_CAMERAS)
    }
    rows = list(generate.twin_frames(frames, {"fps": 15}, lambda x: x))
    assert len(rows) == 3
    for i, (s, a, images) in enumerate(rows):
        np.testing.assert_array_equal(s, states[i])
        np.testing.assert_array_equal(a, states[i + 1])
        assert images == [(0, i), (1, i), (2, i)]
    with pytest.raises(ValueError, match="frequency"):
        list(generate.twin_frames(frames, {"fps": 30}, lambda x: x))
    frames["action"][generate.JOINTS[1]] = np.zeros((3, 1))
    with pytest.raises(AssertionError):
        list(generate.twin_frames(frames, {"fps": 15}, lambda x: x))


def test_single_training_parent_required_and_all_cameras_aligned():
    obs = {
        name: np.ones((3, width))
        for name, width in zip(generate.POSE, (3, 4, 3, 4, 2), strict=True)
    }
    obs.update({c + "_image": np.arange(3) for c in generate.CASA_CAMERAS})
    demo = {"actions": np.zeros((3, 12)), "src_demo_inds": np.array([0, 0]), "obs": obs}
    file = {"data": {"demo_0": demo}, "data/demo_0": demo}
    rows = list(generate.casa_frames(file))
    assert len(rows) == 3 and rows[0][0].shape == (16,) and rows[-1][2] == [2] * 3
    demo["src_demo_inds"][1] = 1
    with pytest.raises(ValueError, match="parent"):
        list(generate.casa_frames(file))
    demo["src_demo_inds"][1] = 0
    obs[generate.POSE[0]] = np.ones((4, 3))
    with pytest.raises(ValueError, match="lengths"):
        list(generate.casa_frames(file))


def test_one_trial_keeps_failure_and_requires_matching_statistics(tmp_path):
    template = {"name": "test", "type": "robosuite", "experiment": {"source": {}, "generation": {}}}
    cfg = generate.generation_config(
        template, {"seed": 7, "template": "test"}, [dict(width=32, height=32)] * 3
    )
    assert cfg["experiment"]["generation"] == dict(guarantee=False, keep_failed=True, num_trials=1)
    assert cfg["experiment"]["source"] == dict(filter_key=None, n=1)
    root = tmp_path / "2026-12-29-12-12-12"
    root.mkdir()
    stats = root / "important_stats.json"
    stats.write_text(json.dumps(dict(num_attempts=1, num_success=0, num_failures=1)))
    failed = root / "demo_failed.hdf5"
    failed.touch()

    def read(path, mode):
        return nullcontext({"data": {"demo_0": 1}})

    assert generate.generated_output(tmp_path, read)[0] == failed
    assert generate.generated_output(tmp_path, read)[1]["success"] is False
    failed.rename(root / "demo.hdf5")
    with pytest.raises(ValueError, match="statistics"):
        generate.generated_output(tmp_path, read)
    failed.touch()
    with pytest.raises(ValueError, match="ambiguous"):
        generate.generated_output(tmp_path, read)


@pytest.mark.parametrize("provider", ["libero", "robocasa", "robotwin"])
def test_sealed_recording_and_carried_lineage(tmp_path, task, provider):
    parent = provider == "robocasa"
    recipe = Recipe(
        schema_version="production/1",
        benchmark=provider,
        recording_seconds=120 if provider == "libero" else None,
        task="unit",
        revision="a" * 40,
        seed=0,
        split="train",
        limit=2,
        parent="source" if parent else None,
        template="kitchen" if parent else None,
    )
    protocol = Version(version_id="protocol", sha256=recipe.digest())
    work = task.config.work[0].model_copy(update=dict(seed=0, work_id="demo-0"))
    config = task.config.model_copy(
        update=dict(
            layout=layout(),
            policy=None,
            action_source="operator" if provider == "libero" else "script",
            protocol=protocol,
            work=(work,),
            participants=tuple(
                Participant(role=role, image_sha256="c" * 64, launch_spec=protocol)
                for role in ("benchmark", "data")
            ),
        )
    )
    task = task.model_copy(
        update=dict(
            config=config,
            binding=task.binding.model_copy(update=dict(config_sha256=config.digest())),
        )
    )
    result = dict(
        episode=0,
        steps=2,
        success=False,
        success_steps=0,
        reason="step_limit" if provider == "libero" else "native_failure",
        work_id=work.work_id,
        binding=task.binding.model_dump(mode="json"),
        recipe=recipe.model_dump(mode="json"),
    )
    payload = canonical(result)
    seal = sha256(payload).hexdigest()
    (tmp_path / "demo-0.json").write_bytes(payload)
    with pytest.raises(ValueError, match="mismatched"):
        convert(tmp_path, task, recipe, "wrong")
    for name in ("demo-0.hdf5", "demo-0.mp4", "generator.log"):
        (tmp_path / name).write_bytes(b"test")
    np.savez(
        tmp_path / "demo-0.npz",
        ns=np.arange(3) * 50_000_000,
        native_success=np.asarray([False, False]),
        actions=np.ones((2, 7)),
    )
    for i in range(3 if provider == "libero" else 2):
        image = np.full((256, 256, 3), i, dtype=np.uint8)
        np.savez(
            tmp_path / f"frame-0-{i}.npz",
            image=image,
            wrist_image=255 - image,
            state=np.arange(8) + 0.1,
        )
    if provider == "libero":
        changed = canonical(dict(result, success_steps=1))
        (tmp_path / "demo-0.json").write_bytes(changed)
        with pytest.raises(ValueError, match="success evidence"):
            convert(tmp_path, task, recipe, sha256(changed).hexdigest())
        (tmp_path / "demo-0.json").write_bytes(payload)
    batch, key = convert(tmp_path, task, recipe, seal)
    (row,) = batch.results
    assert row.native_result == result["reason"] and row.termination == "truncated"
    assert row.source.member.path == "demo-0.hdf5"
    assert row.source.version == Manifest.from_batch(batch).version(key)
    side = Sidecar.model_validate_json(row.trajectory.sidecar.verify(tmp_path).read_bytes())
    assert side.parent_id == recipe.parent and side.split == "train"
    assert bool(side.terminal) == (provider == "libero")
    assert (tmp_path / "generator.log").exists()
    assert any(m.path == "generator.log" for m in batch.attachments) == (provider != "libero")
