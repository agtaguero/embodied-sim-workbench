"""RoboCasa365 v1.0.1 pretrain rollouts using the official Gym adapter and task limits."""

import re
from collections import deque
from hashlib import sha256
from pathlib import Path
from time import perf_counter

import numpy as np

from workers.benchmarks.generate import CASA_CAMERAS
from workers.common.session import event

STATE = (
    ("end_effector_position_relative", 3),
    ("end_effector_rotation_relative", 4),
    ("base_position", 3),
    ("base_rotation", 4),
    ("gripper_qpos", 2),
)
REPLAN = 5
FPS = 20


def validate(case, groups, horizon):
    task = case["task"]
    if (
        case["group"] not in ("atomic_seen", "composite_seen", "composite_unseen")
        or task not in groups[case["group"]]
        or type(case["max_steps"]) is not int
        or case["max_steps"] != horizon(task)
        or type(case["seed"]) is not int
        or case["seed"] != 7
        or type(case["index"]) is not int
        or not 0 <= case["index"] < 50
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}", case["work_id"])
    ):
        raise ValueError("unexpected RoboCasa365 evaluation case")


def frame(obs):
    # Gym has already flipped the simulator's raw image vertically.
    images = {}
    for name in CASA_CAMERAS:
        image = np.ascontiguousarray(obs["video." + name])
        if image.shape != (256, 256, 3) or image.dtype != np.uint8 or np.ptp(image) == 0:
            raise ValueError("invalid RoboCasa365 camera: " + name)
        images[name] = image
    parts = []
    for key, length in STATE:
        value = obs["state." + key]
        if value.shape != (length,) or value.dtype != np.float32 or not np.isfinite(value).all():
            raise ValueError("invalid RoboCasa365 state: " + key)
        parts.append(value)
    return np.concatenate(parts), images


def policy_input(state, images, instruction):
    from PIL import Image

    # All three views are square. OpenPI resize_with_pad uses PIL bilinear with no pad here.
    result = {"observation/state": state, "prompt": instruction}
    for key, camera in zip(("image", "right_image", "wrist_image"), CASA_CAMERAS, strict=True):
        image = Image.fromarray(images[camera]).resize((224, 224), Image.Resampling.BILINEAR)
        result["observation/" + key] = np.asarray(image)
    return result


def initial_digest(sim):
    """Hash the selected reset before any action, using the native replay representation.

    RoboCasa365 1.0.1 uses robosuite 1.5.2. As in robomimic EnvRobosuite.get_state,
    bind the MuJoCo XML and MjSimState.flatten() (time, qpos, qvel). This includes
    object placements that are missing from both the layout ID and the robot vector.
    """
    xml = sim.model.get_xml()
    state = sim.get_state().flatten()
    if (
        not isinstance(xml, str)
        or not xml.strip()
        or state.shape != (1 + sim.model.nq + sim.model.nv,)
        or state.dtype.kind != "f"
        or state.dtype.itemsize != 8
        or not np.isfinite(state).all()
    ):
        raise ValueError("invalid RoboCasa365 initial simulation state")
    digest = sha256(b"robocasa365/1.0.1/reset/1\x00")
    digest.update(sha256(xml.encode()).digest())
    digest.update(state.astype("<f8", copy=False).tobytes())
    return digest.hexdigest()


def episode(case, env, infer, convert_action, directory, *, retain):
    import av

    name = case["work_id"]
    video = directory / (name + ".mp4")
    raw = directory / (name + ".raw")
    if video.exists() or video.is_symlink():
        raise ValueError("recording already exists")
    if retain:
        raw.mkdir()
    start = perf_counter()
    # Each independently selected case starts at the same seeded environment and advances
    # the native reset sequence. Never search for easier scenes using the success result.
    for _ in range(case["index"] + 1):
        obs, _ = env.reset()
    instruction = obs["annotation.human.task_description"]
    native = env.unwrapped.env
    if (
        not isinstance(instruction, str)
        or not instruction.strip()
        or native.obj_instance_split != "pretrain"
        or native.control_freq != FPS
    ):
        raise ValueError("unexpected RoboCasa365 instruction, split or control frequency")
    reset = perf_counter() - start
    initial = round(native.sim.data.time * 1_000_000_000)
    initial_state_sha256 = initial_digest(native.sim)
    event("reset", index=case["index"], task=case["task"])
    horizon = case["max_steps"]
    plan = deque()
    states, actions, times = [], [], []
    recording = 0.0
    frame_count = requests = 0
    success = False
    with av.open(str(video), mode="w") as output:
        stream = output.add_stream("libx264", rate=FPS)
        stream.width = stream.height = 256
        stream.pix_fmt = "yuv420p"
        stream.thread_count = 1
        for step in range(horizon + 1):
            state, images = frame(obs)
            elapsed = round(native.sim.data.time * 1_000_000_000) - initial
            if elapsed != step * (1_000_000_000 // FPS):
                raise ValueError("RoboCasa365 simulation clock diverged")
            before = perf_counter()
            if retain:
                times.append(elapsed)
                states.append(state)
                np.savez(raw / f"frame-{step}.npz", **images)
            # The upstream replay samples the post-action image at t=0,2,... and the last step.
            last = success or step == horizon
            if step and (step % 2 == 1 or last):
                picture = av.VideoFrame.from_ndarray(images[CASA_CAMERAS[0]], format="rgb24")
                output.mux(stream.encode(picture))
                frame_count += 1
            recording += perf_counter() - before
            if last:
                break
            if not plan:
                chunk = np.asarray(infer(policy_input(state, images, instruction)))
                if (
                    chunk.shape != (50, 12)
                    or chunk.dtype.kind != "f"
                    or not np.isfinite(chunk).all()
                ):
                    raise ValueError("invalid RoboCasa365 action chunk")
                plan.extend(chunk[:REPLAN].copy())
                requests += 1
            action = plan.popleft()
            obs, _, _, _, info = env.step(convert_action(action))
            if not isinstance(info["success"], (bool, np.bool_)):
                raise ValueError("missing native RoboCasa365 success indicator")
            success = bool(info["success"])
            actions.append(action)
            if not step:
                event("first-action", index=case["index"])
        before = perf_counter()
        output.mux(stream.encode())
    if retain:
        np.savez(
            raw / "arrays.npz",
            ns=np.asarray(times),
            state=np.stack(states),
            actions=np.stack(actions),
        )
    recording += perf_counter() - before
    return dict(
        steps=len(actions),
        success=success,
        score=int(success),
        instruction=instruction,
        timing=dict(seconds=perf_counter() - start, reset=reset, recording=recording),
        split=native.obj_instance_split,
        layout_id=int(native.layout_id),
        style_id=int(native.style_id),
        frame_count=frame_count,
        observation_count=len(actions) + 1,
        requests=requests,
        replan_steps=REPLAN,
        remaining_actions_discarded=len(plan),
        initial_simulation_ns=initial,
        initial_state_sha256=initial_state_sha256,
        native_state_dim=16,
        native_action_dim=12,
        model_state_dim=32,
        model_action_dim=32,
    )


def run(case, infer, directory, *, retain=False):
    start = perf_counter()
    import gymnasium as gym
    import mujoco
    import robocasa
    import robosuite
    from robocasa.utils.dataset_registry import TARGET_TASKS
    from robocasa.utils.dataset_registry_utils import get_task_horizon
    from robocasa.utils.env_utils import convert_action

    versions = (robocasa.__version__, robosuite.__version__, mujoco.__version__, np.__version__)
    if versions != ("1.0.1", "1.5.2", "3.3.1", "2.2.5"):
        raise RuntimeError("unverified RoboCasa365 simulator")
    validate(case, TARGET_TASKS, get_task_horizon)
    np.random.seed(case["seed"])
    env = gym.make("robocasa/" + case["task"], split="pretrain", seed=case["seed"])
    startup = perf_counter() - start
    try:
        result = episode(case, env, infer, convert_action, Path(directory), retain=retain)
        result["timing"]["startup"] = startup
        return result
    finally:
        env.close()
