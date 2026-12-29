"""Closed offline adapters for the pinned RoboTwin collector and RoboCasa MimicGen."""

import json
import shutil
import subprocess
import sys
from pathlib import Path

from workers.common.session import event

TWIN_CAMERAS = ("cam_head", "cam_left_wrist", "cam_right_wrist")
JOINTS = (
    "left_arm_joint_states",
    "left_ee_joint_states",
    "right_arm_joint_states",
    "right_ee_joint_states",
)
CASA_CAMERAS = ("robot0_agentview_left", "robot0_agentview_right", "robot0_eye_in_hand")
POSE = (
    "robot0_base_to_eef_pos",
    "robot0_base_to_eef_quat",
    "robot0_base_pos",
    "robot0_base_quat",
    "robot0_gripper_qpos",
)
EXPERT_FILE = "data/episode_0000000.hdf5"
PRETRAIN = dict(
    layout_ids=-2, style_ids=-2, layout_and_style_ids=None, obj_instance_split="pretrain"
)


def collect_expert(root, task):
    """Keep upstream seed search, planning, scene checks, replay and native writer."""
    import torch.multiprocessing as mp
    from scripts import collect_data

    mp.set_start_method("spawn", force=True)
    original = collect_data.run

    def single(env, args):
        if args["use_seed"] or not args["collect_data"] or args["embodiment"] != ["aloha-agilex"]:
            raise ValueError("unsupported expert settings")
        args.update(save_path=str(root), episode_num=1)
        original(env, args)

    collect_data.run = single
    try:
        collect_data.main(task, "demo_clean")
        # Importing envs reads ./assets. Keep the upstream check in its own cwd.
        if not collect_data.is_valid_xpolicylab_hdf5(str(root / EXPERT_FILE)):
            raise ValueError("invalid expert replay")
    finally:
        collect_data.run = original


def execute(root, cmd, cwd, timeout):
    with (root / "generator.log").open("ab") as log:
        subprocess.run(
            [sys.executable, *cmd],
            cwd=cwd,
            stdout=log,
            stderr=subprocess.STDOUT,
            check=True,
            timeout=timeout,
            stdin=subprocess.DEVNULL,
        )


def expert(root, recipe):
    # The upstream project and its asset links are installed in the role image.
    task = recipe["task"]
    installed = Path("/app/robotwin/env_cfg/task_config/demo_clean.yml")
    if installed.read_bytes() != Path("/materials/demo_clean.yml").read_bytes():
        raise ValueError("installed expert recipe differs from verified input")
    work = root / "expert"
    work.mkdir()
    execute(root, ["-m", "workers.benchmarks.generate", str(work), task], "/app/robotwin", 360)
    seeds = (work / "seed.txt").read_text().split()
    scene = json.loads((work / "scene_info.json").read_text())
    instructions = json.loads((work / "instruction/episode_0000000.json").read_text())
    if len(seeds) != 1 or int(seeds[0]) != instructions["seed"] or "episode_0" not in scene:
        raise ValueError("incomplete expert replay")
    return work / EXPERT_FILE, dict(
        success=True,
        seed=int(seeds[0]),
        instructions=instructions,
        scene=scene["episode_0"],
        rejected_seeds=int(seeds[0]),
    )


def generation_config(template, recipe, cameras):
    if template["name"] != recipe["template"] or template["type"] != "robosuite":
        raise ValueError("wrong generation template")
    experiment = template["experiment"]
    experiment.update(name="single", render_video=False, seed=recipe["seed"])
    # The pinned generator defaults to the pre-365 object split "train".
    experiment["task"] = {"kwargs": {"obj_instance_split": PRETRAIN["obj_instance_split"]}}
    experiment["source"].update(filter_key=None, n=1)
    experiment["generation"].update(guarantee=False, keep_failed=True, num_trials=1)
    if len({(c["height"], c["width"]) for c in cameras}) != 1:
        raise ValueError("expected matching resolutions")
    template["obs"] = dict(
        collect_obs=True,
        camera_names=list(CASA_CAMERAS),
        camera_height=cameras[0]["height"],
        camera_width=cameras[0]["width"],
    )
    return template


def check_pretrain(data, task):
    env = json.loads(data.attrs["env_args"])
    if (
        list(data) != ["demo_0"]
        or env["env_name"] != task
        or not PRETRAIN.items() <= env["env_kwargs"].items()
    ):
        raise ValueError("expected a single pretrain trajectory for the bound task")
    return env["env_kwargs"]


def augment(root, recipe, cameras):
    import h5py

    source = Path("/materials/source.hdf5")
    with h5py.File(source, "r") as f:
        check_pretrain(f["data"], recipe["task"])
    base = Path("/app/mimicgen")
    template = (
        base / "mimicgen/exps/templates/robocasa/single_stage/kitchen_pnp/PnPCounterToSink.json"
    )
    config = generation_config(json.loads(template.read_bytes()), recipe, cameras)
    prepared = root / "prepared.hdf5"
    spec = root / "generation.json"
    spec.write_text(json.dumps(config))
    execute(
        root,
        [
            "-m",
            "mimicgen.scripts.prepare_src_dataset",
            "--dataset",
            str(source),
            # RoboCasa365 names the task PickPlace*, but this fork registers MG_PnP*.
            "--env_interface",
            "MG_" + config["name"],
            "--output",
            str(prepared),
        ],
        base,
        120,
    )
    execute(
        root,
        [
            "-m",
            "mimicgen.scripts.generate_dataset_multicore",
            "--config",
            str(spec),
            "--source",
            str(prepared),
            "--folder",
            str(root / "generated"),
            "--num_procs",
            "1",
        ],
        base,
        300,
    )
    return generated_output(root / "generated/single", h5py.File)


def generated_output(parent, reader):
    # The pinned multicore writer nests each invocation under a timestamp.
    runs = list(parent.glob("*/important_stats.json"))
    if len(runs) != 1:
        raise ValueError("expected a single completed generator invocation")
    folder = runs[0].parent
    stats = json.loads((folder / "important_stats.json").read_bytes())
    found = []
    for name in ("demo", "demo_failed"):
        path = folder / (name + ".hdf5")
        if path.is_file():
            with reader(path, "r") as f:
                if len(f["data"]):
                    found.append((path, dict(success=name == "demo", stats=stats)))
    if len(found) != 1:
        raise ValueError("ambiguous native generation outcome")
    path, result = found[0]
    if (
        stats["num_attempts"] != 1
        or stats["num_problematic"] != 0
        or stats["num_success"] != int(result["success"])
        or stats["num_failures"] != int(not result["success"])
    ):
        raise ValueError("native statistics contradict generated data")
    return path, result


def twin_frames(file, layout, decode):
    import numpy as np

    if int(file["additional_info/frequency"][()]) != layout["fps"]:
        raise ValueError("unexpected native frequency")
    vectors = []
    for key in ("state", "action"):
        vectors.append(np.concatenate([file[key][k][:] for k in JOINTS], axis=1))
    states, actions = vectors
    np.testing.assert_array_equal(states[1:], actions[:-1])
    for i, (state, action) in enumerate(zip(states, actions, strict=True)):
        yield state, action, [decode(file["vision"][k]["colors"][i]) for k in TWIN_CAMERAS]


def check_casa_frequency(demo, env_kwargs, fps):
    import numpy as np

    n = len(demo["actions"])
    if "control_freq" in env_kwargs:
        frequency = env_kwargs["control_freq"]
        if isinstance(frequency, bool) or frequency != fps:
            raise ValueError("unexpected native control frequency")
    elif n < 2:
        raise ValueError("cannot verify native frequency from a single state")

    # MimicGen may omit the environment default. In robosuite 1.5.2 the first
    # scalar of each flattened pre-action state is MuJoCo time in seconds.
    states = demo.get("states")
    if states is None or states.ndim != 2 or len(states) != n or not states.size:
        raise ValueError("expected one native simulator clock reading per action")
    times = states[:, 0]
    if (
        times.dtype.kind != "f"
        or not np.isfinite(times).all()
        or np.any(np.diff(times) <= 0)
        or not np.allclose(times - times[0], np.arange(n) / fps, rtol=0, atol=1e-9)
    ):
        raise ValueError("native simulator clock differs from layout frequency")


def casa_frames(file):
    import numpy as np

    group = file["data/demo_0"]
    parents = group["src_demo_inds"][:]
    labels = group["src_demo_labels"][:]
    n = len(group["actions"])
    if (
        parents.shape != (2,)
        or np.any(parents != 0)
        or labels.shape != (n, 1)
        or np.any(labels != 0)
    ):
        raise ValueError("unexpected parent")
    obs = group["obs"]
    if any(len(obs[name]) != n for name in (*POSE, *(c + "_image" for c in CASA_CAMERAS))):
        raise ValueError("observation and action lengths differ")
    for i, action in enumerate(group["actions"]):
        yield (
            np.concatenate([obs[k][i] for k in POSE]),
            action,
            [obs[k + "_image"][i] for k in CASA_CAMERAS],
        )


def generate(root, task, recipe):
    import h5py
    import imageio
    import numpy as np

    layout = task["config"]["layout"]
    cameras = layout["cameras"]
    twin = recipe["benchmark"] == "robotwin"
    event("ready")
    path, result = expert(root, recipe) if twin else augment(root, recipe, cameras)
    name = task["config"]["work"][0]["work_id"]
    native = root / (name + ".hdf5")
    shutil.copyfile(path, native)
    actions = []
    with (
        h5py.File(native, "r") as f,
        imageio.get_writer(
            str(root / (name + ".mp4")), fps=layout["fps"], codec="libx264"
        ) as video,
    ):
        if twin:
            sys.path.insert(0, "/app/robotwin")
            from data.decode_image_bit import decode_image_bit

            frames = twin_frames(f, layout, decode_image_bit)
        else:
            env_kwargs = check_pretrain(f["data"], recipe["task"])
            check_casa_frequency(f["data/demo_0"], env_kwargs, layout["fps"])
            frames = casa_frames(f)
        for i, (state, action, images) in enumerate(frames):
            if (
                i >= recipe["limit"]
                or state.shape != (len(layout["state"]),)
                or action.shape != (len(layout["actions"]),)
                or not np.isfinite(state).all()
                or not np.isfinite(action).all()
            ):
                raise ValueError("unexpected native steps or channels")
            frame = {}
            for c, image in zip(cameras, images, strict=True):
                if image.shape != (c["height"], c["width"], 3) or image.dtype != np.uint8:
                    raise ValueError("unexpected native image")
                frame[c["name"]] = image
            np.savez(root / f"frame-0-{i}.npz", state=state, **frame)
            actions.append(action)
            video.append_data(images[0])
    if not actions:
        raise ValueError("empty native trajectory")
    ns = [round(i * 1e9 / layout["fps"]) for i in range(len(actions) + 1)]
    np.savez(root / (name + ".npz"), actions=actions, ns=ns)
    return dict(
        **result,
        steps=len(actions),
        engine_done=False,
        reason="success" if result["success"] else "native_failure",
    )


if __name__ == "__main__":
    collect_expert(Path(sys.argv[1]), sys.argv[2])
