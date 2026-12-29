"""Compare fixed-noise joint chunks in separate upstream and worker processes.

Use XPolicyLab e17e8b09 for RoboTwin and ef2cc0de for RoboDojo. Mount the
matching <benchmark>/env_cfg next to XPolicyLab, put the adapter's own
policy/Pi_05/openpi/src first on PYTHONPATH for 'reference' and the pinned
workbench OpenPI for 'compare'. Both processes use the same read-only
/inputs, one GPU, JAX flags, source frames and output archive.
"""

import argparse
import io
import json
import os
import shutil
from pathlib import Path
from zipfile import ZipFile

import numpy as np
import pyarrow.parquet as pq

from workbench.benchmarks.protocols import required_protocols


def dojo_frames(root):
    """Official RoboDojo LeRobot 2.1 sample episode 3012, including its three videos."""
    import av

    item = json.loads((root / "meta/episodes.jsonl").read_text().splitlines()[3012])
    table = pq.read_table(next((root / "data").glob("*/episode_003012.parquet")))
    assert item["episode_index"] == 3012 and item["length"] == len(table) == 203
    indices = (0, 65, 140)
    frames = [
        dict(
            prompt=item["tasks"][0],
            state=np.asarray(table["observation.state"][i].as_py(), dtype=np.float32),
        )
        for i in indices
    ]
    for camera in ("cam_high", "cam_left_wrist", "cam_right_wrist"):
        video = next(
            (root / "videos").glob(f"*/observation.images.{camera}/episode_003012.mp4")
        )
        with av.open(str(video)) as decoder:
            for i, frame in enumerate(decoder.decode(video=0)):
                if i in indices:
                    frames[indices.index(i)][camera] = frame.to_ndarray(format="rgb24")
            assert i + 1 == len(table)
    return frames


def twin_frames(path):
    """Workbench RoboTwin beat_block_hammer native expert export."""
    from PIL import Image

    with ZipFile(path) as archive:
        prompt = json.loads(archive.read("lerobot/meta/tasks.jsonl"))["task"]
        table = pq.read_table(
            io.BytesIO(archive.read("lerobot/data/chunk-000/episode_000000.parquet"))
        )
    frames = []
    for i in (0, 38, 76):
        obs = dict(
            prompt=prompt, state=np.asarray(table["state"][i].as_py(), dtype=np.float32)
        )
        for key in ("cam_head", "cam_left_wrist", "cam_right_wrist"):
            with Image.open(io.BytesIO(table[key][i].as_py()["bytes"])) as image:
                obs["cam_high" if key == "cam_head" else key] = np.asarray(
                    image.convert("RGB")
                )
        frames.append(obs)
    return frames


def reference(benchmark, seed):
    from openpi.training import config
    from XPolicyLab.policy.Pi_05 import model

    assert Path(config.__file__).is_relative_to(Path(model.__file__).parent / "openpi")
    root = Path("/inputs")
    cache = Path(os.environ["OPENPI_DATA_HOME"]) / "big_vision"
    cache.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(
        root / "tokenizer/paligemma_tokenizer.model",
        cache / "paligemma_tokenizer.model",
    )
    dojo = benchmark == "RoboDojo"
    # e17e8b09 does not publish the named AgileX training recipe. Use the
    # stock dual-arm inference transforms with explicit AgileX profile,
    # checkpoint and normalization overrides. This tests adapter parity.
    checkpoint = (
        root / f"robodojo/seed-{seed}/59999"
        if dojo
        else root / "robotwin/RoboTwin-lerobot_v30-aloha_agilex-joint-0/29999"
    )
    policy = model.Model(
        dict(
            task_name="stack_bowls" if dojo else "beat_block_hammer",
            action_type="joint",
            env_cfg_type="arx_x5" if dojo else "aloha_agilex",
            repo_id="arx_x5_sim" if dojo else "RoboTwin_lerobot_v30",
            model_path=str(checkpoint),
            train_config_name=f"pi05_base_aloha_full_sim_arx-x5_seed_{seed}",
            checkpoint_num=int(checkpoint.name),
        )
    )

    def infer(obs, noise):
        fields = [
            "left_arm_joint_state",
            "left_ee_joint_state",
            "right_arm_joint_state",
            "right_ee_joint_state",
        ]
        vision = {
            "cam_head" if k == "cam_high" else k: {"color": v}
            for k, v in obs.items()
            if k.startswith("cam_")
        }
        state = dict(zip(fields, np.split(obs["state"], [6, 7, 13]), strict=True))
        policy.update_obs(
            {"vision": vision, "state": state, "instruction": obs["prompt"]}
        )
        actions = policy.get_action(noise=noise)
        return np.stack([np.concatenate([a[k] for k in fields]) for a in actions])

    return infer


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=["reference", "compare"])
    parser.add_argument("benchmark", choices=["RoboDojo", "RoboTwin"])
    parser.add_argument("seed", type=int)
    parser.add_argument("source", type=Path)
    parser.add_argument("archive", type=Path)
    args = parser.parse_args()
    plan = required_protocols()[args.benchmark]["cases"]
    case = next(row for row in plan if row["seed"] == args.seed)
    dojo = args.benchmark == "RoboDojo"
    frames = dojo_frames(args.source) if dojo else twin_frames(args.source)
    if args.mode == "reference":
        infer = reference(args.benchmark, args.seed)
        outputs = {}
    else:
        from workers.policies import robodojo, robotwin

        infer = (robodojo if dojo else robotwin).load(case)
        with np.load(args.archive, allow_pickle=False) as archive:
            outputs = dict(archive)
    for i, frame in enumerate(frames):
        noise = np.random.default_rng(123 + i).standard_normal(
            (50, 32), dtype=np.float32
        )
        for repeat in range(3):
            result = infer(frame, noise=noise)
            assert result.shape == (50, 14) and np.isfinite(result).all()
            key = f"actions_{i}"
            if args.mode == "reference" and not repeat:
                outputs[key] = result.copy()
            np.testing.assert_allclose(result, outputs[key], atol=1e-5, rtol=1e-5)
            print(i, repeat, float(np.max(np.abs(result - outputs[key]))), flush=True)
    if args.mode == "reference":
        with args.archive.open("xb") as file:
            np.savez(file, **outputs)


if __name__ == "__main__":
    main()
