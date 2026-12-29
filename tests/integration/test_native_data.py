"""Exercise the two native file layouts independently of the simulation engines."""

import json
import sys
from contextlib import nullcontext
from hashlib import sha256
from types import SimpleNamespace

import numpy as np
import pytest

from contracts import Version
from contracts.api import Manifest
from contracts.api.production import Recipe
from contracts.execution import Participant
from contracts.trajectory import Sidecar
from workbench.benchmarks.libero import layout
from workers.benchmarks import generate, produce
from workers.common.session import canonical
from workers.data.production import convert


@pytest.mark.parametrize("valid", [True, False])
def test_expert_validates_in_the_collectors_working_directory(tmp_path, monkeypatch, valid):
    import torch.multiprocessing as mp

    calls = []

    def collect(env, settings):
        calls.append((env, settings["save_path"], settings["episode_num"]))

    def main(task, policy):
        assert policy == "demo_clean"
        collector.run(task, dict(use_seed=False, collect_data=True, embodiment=["aloha-agilex"]))

    def check(path):
        calls.append(path)
        return valid

    collector = SimpleNamespace(main=main, run=collect, is_valid_xpolicylab_hdf5=check)
    monkeypatch.setitem(sys.modules, "scripts", SimpleNamespace(collect_data=collector))
    monkeypatch.setattr(mp, "set_start_method", lambda *args, **kwargs: None)
    with nullcontext() if valid else pytest.raises(ValueError, match="invalid expert"):
        generate.collect_expert(tmp_path, "beat_block_hammer")
    assert collector.run is collect
    assert calls == [
        ("beat_block_hammer", str(tmp_path), 1),
        str(tmp_path / "data/episode_0000000.hdf5"),
    ]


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


@pytest.fixture
def casa_demo():
    obs = {
        name: np.ones((3, width))
        for name, width in zip(generate.POSE, (3, 4, 3, 4, 2), strict=True)
    }
    images = np.arange(9, dtype=np.uint8).reshape(3, 1, 1, 3)
    obs.update({c + "_image": images for c in generate.CASA_CAMERAS})
    return {
        "actions": np.zeros((3, 12)),
        "states": np.array([[0.5, 1.0], [0.55, 2.0], [0.6, 3.0]]),
        "src_demo_inds": np.array([0, 0]),
        "src_demo_labels": np.zeros((3, 1), dtype=int),
        "obs": obs,
    }


def test_single_training_parent_required_and_all_cameras_aligned(casa_demo):
    demo = casa_demo
    file = {"data": {"demo_0": demo}, "data/demo_0": demo}
    rows = list(generate.casa_frames(file))
    assert len(rows) == 3 and rows[0][0].shape == (16,)
    for image in rows[-1][2]:
        np.testing.assert_array_equal(image, [[[6, 7, 8]]])
    demo["src_demo_inds"][1] = 1
    with pytest.raises(ValueError, match="parent"):
        list(generate.casa_frames(file))
    demo["src_demo_inds"][1] = 0
    demo["src_demo_labels"][1] = 1
    with pytest.raises(ValueError, match="parent"):
        list(generate.casa_frames(file))
    demo["src_demo_labels"][1] = 0
    demo["obs"][generate.POSE[0]] = np.ones((4, 3))
    with pytest.raises(ValueError, match="lengths"):
        list(generate.casa_frames(file))


@pytest.mark.parametrize(
    "fps,metadata,valid",
    [
        (20, {}, True),
        (20, {"control_freq": 20.0}, True),
        (30, {}, False),
        (20, {"control_freq": 30}, False),
        (30, {"control_freq": 30}, False),
    ],
)
def test_casa_verifies_native_clock_before_sealing(
    tmp_path, monkeypatch, casa_demo, fps, metadata, valid
):
    recipe = dict(benchmark="robocasa", task="PickPlaceCounterToSink", limit=3)
    config = dict(
        work=[dict(work_id="demo-0")],
        layout=dict(
            fps=fps,
            state=range(16),
            actions=range(12),
            cameras=[dict(name=c, height=1, width=1) for c in generate.CASA_CAMERAS],
        ),
    )
    env = dict(env_name=recipe["task"], env_kwargs=generate.PRETRAIN | metadata)

    class Data(dict):
        attrs = {"env_args": json.dumps(env)}

    file = {"data": Data(demo_0=casa_demo), "data/demo_0": casa_demo}
    source = tmp_path / "generated.hdf5"
    source.touch()
    monkeypatch.setattr(generate, "augment", lambda *args: (source, dict(success=True)))
    monkeypatch.setitem(sys.modules, "h5py", SimpleNamespace(File=lambda *a: nullcontext(file)))
    frames = []
    writer = SimpleNamespace(append_data=frames.append)
    monkeypatch.setitem(
        sys.modules, "imageio", SimpleNamespace(get_writer=lambda *a, **kw: nullcontext(writer))
    )
    task = dict(config=config, binding={})
    if not valid:
        with pytest.raises(ValueError, match="frequency"):
            produce.run(tmp_path, task, recipe)
        assert not frames and not list(tmp_path.glob("*.npz"))
        assert not (tmp_path / "sealed").exists()
        return
    produce.run(tmp_path, task, recipe)
    assert (tmp_path / "sealed").is_file() and len(frames) == 3
    with np.load(tmp_path / "demo-0.npz") as trace:
        np.testing.assert_array_equal(trace["ns"], [0, 50_000_000, 100_000_000, 150_000_000])


@pytest.mark.parametrize(
    "states",
    [None, np.empty((3, 0)), np.zeros((2, 4)), [[0.5], [np.nan], [0.6]], [[0.5], [0.54], [0.6]]],
)
def test_casa_rejects_missing_or_irregular_clock_even_with_matching_metadata(casa_demo, states):
    if states is None:
        del casa_demo["states"]
    else:
        casa_demo["states"] = np.asarray(states)
    with pytest.raises(ValueError, match="clock"):
        generate.check_casa_frequency(casa_demo, {"control_freq": 20}, 20)


def test_casa_single_step_requires_explicit_frequency():
    demo = {"actions": np.zeros((1, 12)), "states": np.array([[0.5, 1.0]])}
    with pytest.raises(ValueError, match="frequency"):
        generate.check_casa_frequency(demo, {}, 20)
    generate.check_casa_frequency(demo, {"control_freq": 20}, 20)


def test_casa_explicit_interface_and_pretrain_split(tmp_path, monkeypatch):
    task = "PickPlaceCounterToSink"
    recipe = dict(task=task, template="PnPCounterToSink", seed=3)
    env = dict(
        layout_ids=-2, style_ids=-2, layout_and_style_ids=None, obj_instance_split="pretrain"
    )

    class Data(dict):
        @property
        def attrs(self):
            return dict(env_args=json.dumps(dict(env_name=task, env_kwargs=env)))

    data = Data(demo_0={})
    monkeypatch.setitem(
        sys.modules, "h5py", SimpleNamespace(File=lambda *args: nullcontext({"data": data}))
    )
    template = dict(
        type="robosuite", name=recipe["template"], experiment=dict(source={}, generation={})
    )
    monkeypatch.setattr(generate.Path, "read_bytes", lambda path: json.dumps(template).encode())
    commands = []
    monkeypatch.setattr(generate, "execute", lambda root, cmd, cwd, timeout: commands.append(cmd))
    monkeypatch.setattr(generate, "generated_output", lambda *args: None)
    generate.augment(tmp_path, recipe, [dict(width=128, height=128)] * 3)
    prep, run = commands
    assert prep[:2] == ["-m", "mimicgen.scripts.prepare_src_dataset"]
    assert prep[prep.index("--env_interface") + 1] == "MG_PnPCounterToSink"
    assert run[run.index("--source") + 1] == prep[prep.index("--output") + 1]
    cfg = json.loads((tmp_path / "generation.json").read_text())
    assert cfg["experiment"]["task"]["kwargs"]["obj_instance_split"] == "pretrain"
    for key, bad in (
        ("obj_instance_split", "target"),
        ("layout_ids", -3),
        ("layout_and_style_ids", [[1, 1]]),
    ):
        with monkeypatch.context() as patch:
            patch.setitem(env, key, bad)
            with pytest.raises(ValueError, match="pretrain"):
                generate.check_pretrain(data, task)
    with pytest.raises(ValueError, match="pretrain"):
        generate.check_pretrain(data, "Other")
    data["demo_1"] = {}
    with pytest.raises(ValueError, match="pretrain"):
        generate.check_pretrain(data, task)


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
    counts = dict(num_attempts=1, num_success=0, num_failures=1, num_problematic=0)
    stats.write_text(json.dumps(counts))
    failed = root / "demo_failed.hdf5"
    failed.touch()

    def read(path, mode):
        return nullcontext({"data": {"demo_0": 1}})

    assert generate.generated_output(tmp_path, read)[0] == failed
    assert generate.generated_output(tmp_path, read)[1]["success"] is False
    stats.write_text(json.dumps(counts | dict(num_problematic=1)))
    with pytest.raises(ValueError, match="statistics"):
        generate.generated_output(tmp_path, read)
    stats.write_text(json.dumps(counts))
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
