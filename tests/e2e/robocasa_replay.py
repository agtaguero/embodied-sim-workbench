"""Prepare one verified pretrain episode or replay native states in the RoboCasa365 role."""

import hashlib
import json
import sys
import tarfile
from pathlib import Path
from tempfile import TemporaryDirectory

import h5py
import numpy as np

ARCHIVE = "0d97a84e438e82fc40704e52ea52132d202387575fccd81ae1487030b8048ed5"
TASK = "PickPlaceCounterToSink"


def sha256(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def prepare(archive, output, index):
    """Repackage native extras using the official playback reader, never infer from observations."""
    import pandas as pd
    from robocasa.utils import lerobot_utils as lu

    from contracts.api.production import TrainingParent

    if sha256(archive) != ARCHIVE:
        raise ValueError("expected the 20250819 human pretrain archive")
    if not 0 <= index < 108:
        raise ValueError("episode is outside the training archive")
    episode_id = f"episode_{index:06d}"
    parquet = f"data/chunk-000/{episode_id}.parquet"
    with TemporaryDirectory() as folder, tarfile.open(archive) as tar:
        root = Path(folder)
        for name in (
            parquet,
            "meta/info.json",
            "meta/modality.json",
            "extras/dataset_meta.json",
            f"extras/{episode_id}/states.npz",
            f"extras/{episode_id}/model.xml.gz",
            f"extras/{episode_id}/ep_meta.json",
        ):
            path = root / name
            path.parent.mkdir(exist_ok=True, parents=True)
            with tar.extractfile("lerobot/" + name) as file:
                path.write_bytes(file.read())
        info = json.loads((root / "meta/info.json").read_bytes())
        meta = json.loads((root / "extras/dataset_meta.json").read_bytes())
        env = lu.get_env_metadata(root)
        states = lu.get_episode_states(root, index)
        actions = lu.get_episode_actions(root, index)
        model = lu.get_episode_model_xml(root, index)
        episode = lu.get_episode_meta(root, index)

        raw = pd.read_parquet(root / parquet)
        if (
            info["splits"] != {"train": "0:108"}
            or info["fps"] != 20
            or env["env_name"] != TASK
            or env["env_kwargs"]["obj_instance_split"] != "pretrain"
            or states.ndim != 2
            or not len(states)
            or len(states) != len(raw)
            or actions.shape != (len(states), 12)
            or not np.isfinite(states).all()
            or not np.isfinite(actions).all()
        ):
            raise ValueError("unexpected pretrain source")
        np.testing.assert_array_equal(raw["episode_index"], index)
        np.testing.assert_array_equal(raw["frame_index"], np.arange(len(states)))
        np.testing.assert_allclose(raw["timestamp"], np.arange(len(states)) / 20, atol=1e-6)
        np.testing.assert_array_equal(
            lu.reorder_hdf5_action(actions, lu.get_modality_dict(root)), np.stack(raw["action"])
        )

    output.mkdir()
    source = output / "source.hdf5"
    with h5py.File(source, "x") as file:
        data = file.create_group("data")
        for key, value in meta.items():
            data.attrs[key] = json.dumps(value) if isinstance(value, dict) else value
        data.attrs["total"] = len(states)
        demo = data.create_group("demo_0")
        demo.attrs["num_samples"] = len(states)
        demo.attrs["model_file"] = model
        demo.attrs["ep_meta"] = json.dumps(episode)
        demo["states"] = states
        demo["actions"] = actions
        demo["rewards"] = raw["next.reward"].to_numpy()
        demo["dones"] = raw["next.done"].to_numpy()
    with h5py.File(source, "r") as file:
        demo = file["data/demo_0"]
        np.testing.assert_array_equal(demo["states"][:], states)
        np.testing.assert_array_equal(demo["actions"][:], actions)
        if (
            demo.attrs["model_file"] != model
            or json.loads(demo.attrs["ep_meta"]) != episode
            or json.loads(file["data"].attrs["env_args"]) != env
        ):
            raise ValueError("native episode metadata changed")
    parent = TrainingParent(
        trajectory_id=f"counter-sink-pretrain-20250819-{index:06d}",
        task=TASK,
        split="train",
        sha256=sha256(source),
    )
    (output / "parent.json").write_bytes(parent.canonical_bytes())
    print(ARCHIVE, parent.trajectory_id, parent.sha256, len(states))


def replay(path, expected):
    """Replay each pre-action state and check success after actions, as in MimicGen."""
    import mujoco
    import robomimic.utils.env_utils as env_utils
    import robomimic.utils.file_utils as file_utils

    from workers.benchmarks.generate import POSE, check_pretrain

    meta = file_utils.get_env_metadata_from_dataset(dataset_path=str(path))
    env = env_utils.create_env_for_data_processing(
        env_meta=meta, camera_names=[], camera_height=128, camera_width=128, reward_shaping=False
    )
    with h5py.File(path, "r") as file:
        check_pretrain(file["data"], TASK)
        demo = file["data/demo_0"]
        env.reset()
        env.reset_to(dict(model=demo.attrs["model_file"], ep_meta=demo.attrs["ep_meta"]))
        states = demo["states"][:]
        actions = demo["actions"][:]
        sim = env.base_env.sim
        if len(states) != len(actions) or not len(states):
            raise ValueError("expected one simulator state per action")
        hits = 0
        error = 0.0
        for i, state in enumerate(states):
            obs = env.reset_to(dict(states=state))
            np.testing.assert_array_equal(sim.get_state().flatten(), state)
            if i:
                hits += int(env.is_success()["task"])
            if "obs" in demo:
                # The gripper uses qpos after integration. robosuite 1.5.2 reads the
                # cached body and site transforms before the final Euler integration.
                np.testing.assert_array_equal(obs[POSE[-1]], demo["obs"][POSE[-1]][i])
                if i:
                    if sim.model.opt.integrator != mujoco.mjtIntegrator.mjINT_EULER:
                        raise ValueError("unexpected integrator for cached transforms")
                    mujoco.mj_integratePos(
                        sim.model._model, sim.data.qpos, sim.data.qvel, -sim.model.opt.timestep
                    )
                    sim.forward()
                    obs = env.get_observation()
                for key in POSE[:-1]:
                    stored = demo["obs"][key][i]
                    np.testing.assert_allclose(obs[key], stored, rtol=0, atol=1e-5)
                    error = max(error, float(np.max(np.abs(obs[key] - stored))))
        # Success is measured after each action. The last post-state is not on disk.
        env.reset_to(dict(states=states[-1]))
        env.step(actions[-1])
        hits += int(env.is_success()["task"])
        print(path.name, len(states), hits, expected, "peak pose difference", error, flush=True)
        if bool(hits) != (expected == "success"):
            raise ValueError("replayed outcome differs from native result")


if __name__ == "__main__":
    mode, src, arg, *extra = sys.argv[1:]
    if mode == "prepare" and len(extra) == 1:
        prepare(Path(src), Path(arg), int(extra[0]))
    elif mode == "replay" and not extra and arg in {"success", "native_failure"}:
        replay(Path(src), arg)
    else:
        raise ValueError("expected prepare ARCHIVE OUTPUT INDEX or replay HDF5 OUTCOME")
