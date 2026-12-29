"""LIBERO with OpenPI example controls. Simulator image uses Python 3.8."""

import json
import os
import random
from collections import deque
from pathlib import Path
from time import perf_counter
from uuid import uuid4

from workers.common.device import admit
from workers.common.session import assignment, connect, event, exchange, receive, send


def observe(observation):
    import numpy as np
    from examples.libero.main import _quat2axisangle

    def image(key):
        frame = np.ascontiguousarray(observation[key][::-1, ::-1])
        if frame.shape != (256, 256, 3) or frame.dtype != np.uint8 or frame.std() <= 1:
            raise ValueError("unexpected LIBERO camera")
        return frame

    return dict(
        image=image("agentview_image"),
        wrist_image=image("robot0_eye_in_hand_image"),
        state=np.concatenate(
            [
                observation["robot0_eef_pos"],
                _quat2axisangle(observation["robot0_eef_quat"].copy()),
                observation["robot0_gripper_qpos"],
            ]
        ),
    )


def policy_input(frame, prompt):
    from openpi_client import image_tools

    views = {
        "observation/" + name: image_tools.convert_to_uint8(
            image_tools.resize_with_pad(frame[name], 224, 224)
        )
        for name in ("image", "wrist_image")
    }
    return {**views, "observation/state": frame["state"], "prompt": prompt}


def episode(stream, task, item, index, retain, env, initial, directory, *, limit=220, timing=None):
    import imageio
    import numpy as np
    from examples.libero.main import LIBERO_DUMMY_ACTION
    from openpi_client import msgpack_numpy

    started = perf_counter()
    reset_id = uuid4().hex
    env.reset()
    obs = env.set_init_state(initial)
    for _ in range(10):
        obs, _, done, _ = env.step(LIBERO_DUMMY_ACTION)
        if done or env.env.done:
            raise RuntimeError("unexpected termination during settling")
    reset_seconds = perf_counter() - started
    event("reset", index=index, reset_id=reset_id)
    plan = deque()
    times = []
    actions = []
    applied = []
    gripper = env.robots[0].gripper
    controller = env.robots[0].controller
    original = gripper.format_action
    scale = controller.scale_action
    arm = []

    def scaled(value):
        result = scale(value)
        low, high = controller.input_min, controller.input_max
        fraction = (np.clip(actions[-1][:6], low, high) - low) / (high - low)
        expected = controller.output_min + fraction * (
            controller.output_max - controller.output_min
        )
        np.testing.assert_allclose(result, expected, atol=1e-6, rtol=1e-6)
        arm.append(result.tolist())
        return result

    def mapped(value):
        direction = np.sign(actions[-1][6])
        expected = np.clip(gripper.current_action + np.array([-direction, direction]) * 0.01, -1, 1)
        result = original(value)
        np.testing.assert_allclose(result, expected, atol=1e-6, rtol=1e-6)
        applied.append(result.tolist())
        return result

    gripper.format_action = mapped
    controller.scale_action = scaled
    name = item["work_id"]
    video = directory / (name + ".mp4")
    before_video = perf_counter()
    writer = imageio.get_writer(str(video), fps=20, codec="libx264", pixelformat="yuv420p")
    recording = perf_counter() - before_video
    try:
        for step in range(limit):
            frame = observe(obs)
            times.append(round(env.sim.data.time * 1e9))
            before_video = perf_counter()
            writer.append_data(frame["image"])
            recording += perf_counter() - before_video
            if retain:
                np.savez(directory / f"frame-{index}-{step}.npz", **frame)
            if not plan:
                cursor = {"work_id": name, "reset_id": reset_id, "step": step}
                payload = msgpack_numpy.packb(policy_input(frame, item["instruction"]))
                chunk = np.asarray(exchange(stream, task, cursor, payload))
                if chunk.shape != (10, 7) or not np.isfinite(chunk).all():
                    raise ValueError("invalid response")
                plan.extend(chunk[:5].tolist())
            command = plan.popleft()
            actions.append(command)
            before = len(applied)
            obs, reward, success, _ = env.step(command)
            if step == 0:
                event("first-action", index=index)
            if (
                len(arm) != step + 1
                or len(applied) <= before
                or np.max(np.abs(applied[before:])) > 1
            ):
                raise ValueError("missing or invalid native gripper command")
            if success or env.env.done:
                break
    finally:
        before_video = perf_counter()
        writer.close()
        recording += perf_counter() - before_video
        gripper.format_action = original
        controller.scale_action = scale
    times.append(round(env.sim.data.time * 1e9))
    if retain:
        np.savez(directory / f"frame-{index}-{len(actions)}.npz", **observe(obs))
    native = {
        "episode": index,
        "work_id": name,
        "steps": len(actions),
        "success": bool(success),
        "engine_done": bool(env.env.done),
        "reward": float(reward),
        "reset_id": reset_id,
        "remaining_actions_discarded": len(plan),
        "replan_steps": 5,
        "outside_by_channel": np.sum(np.abs(actions) > 1.00001, axis=0).tolist(),
        "gripper_outside": sum(abs(row[6]) > 1.00001 for row in actions),
        "native_gripper_bounds": [float(np.min(applied)), float(np.max(applied))],
        "native_gripper_count": len(applied),
    }
    if retain:
        np.savez(
            directory / (name + ".npz"),
            ns=np.asarray(times),
            actions=np.asarray(actions),
            gripper=np.asarray(applied),
            scaled_arm=np.asarray(arm),
        )
    (directory / (name + ".json")).write_text(json.dumps(native, allow_nan=False))
    if timing is not None:
        timing.update(seconds=perf_counter() - started, reset=reset_seconds, recording=recording)
    event("episode", **native)
    return len(actions)


def main():
    task, retain = assignment()
    admit(True)
    event("loading")
    import numpy as np
    from examples.libero import main as upstream
    from libero.libero import benchmark
    from OpenGL import GL

    work = task["config"]["work"]
    seed = work[0]["seed"]
    random.seed(seed)
    np.random.seed(seed)
    suite = benchmark.get_benchmark_dict()["libero_spatial"](task_order_index=0)
    initial = suite.get_task_init_states(0)
    env, prompt = upstream._get_libero_env(suite.get_task(0), 256, seed)
    directory = Path("/out") / os.environ["POD_UID"]
    directory.mkdir(exist_ok=False)
    try:
        renderer = GL.glGetString(GL.GL_RENDERER)
        if env.env.control_freq != 20 or not renderer or b"NVIDIA" not in renderer:
            raise RuntimeError("invalid device or control frequency")
        event("ready", renderer=renderer.decode())
        with connect() as stream:
            stream.settimeout(230)
            start = int(os.environ.get("WORK_INDEX", 0))
            split = "WORK_INDEX" in os.environ
            for index, item in enumerate(work[start:], start):
                if item["instruction"] != prompt or item["seed"] != seed:
                    raise ValueError("different task or seed")
                if split:
                    random.seed(seed + index)
                    np.random.seed(seed + index)
                    env.seed(seed + index)
                steps = episode(
                    stream,
                    task,
                    item,
                    index,
                    item["work_id"] in retain,
                    env,
                    initial[index],
                    directory,
                )
                if split:
                    send(stream, f"batch {index} {steps}".encode())
                    answer = receive(stream)
                    if answer == b"committed":
                        break
                    if answer != b"continue" or index + 1 == len(work):
                        raise RuntimeError("unconfirmed batch")
            if not split:
                send(stream, b"finish")
                if receive(stream) != b"committed":
                    raise RuntimeError("unconfirmed result")
            send(stream, b"stop")
            event("closed")
    finally:
        env.close()


if __name__ == "__main__":
    main()
