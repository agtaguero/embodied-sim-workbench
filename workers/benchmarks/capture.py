"""Offscreen LIBERO demonstrations, with browser controls in place of a local device."""

import base64
import json
import os
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from workers.benchmarks.libero import observe
from workers.common.session import canonical, digest, event, request


def live_exchange(binding):
    url = "/v1/projects/{project_id}/runs/{run_id}/exchange".format(**binding)
    return lambda frame: request(url, "POST", canonical(frame))


def commands(binding, exchange, initial, limit, seconds, *, clock=time.monotonic):
    """Freeze physics while disconnected. Never repeat an unacknowledged command."""
    import cv2

    steps = seq = 0
    phase = "preview"
    reason = None
    deadline = clock() + 300
    image = initial
    while True:
        ok, buf = cv2.imencode(".jpg", image[:, :, ::-1])
        if not ok:
            raise RuntimeError("failed to encode preview")
        frame = dict(
            attempt=binding["attempt_id"],
            sequence=seq,
            phase=phase,
            steps=steps,
            recording_seconds=seconds,
            limit=limit,
            jpeg=base64.b64encode(buf).decode(),
        )
        while True:
            reply = exchange(frame)
            if phase == "sealed":
                return reason
            now = clock()
            if now >= deadline:
                raise TimeoutError(
                    "idle preview" if phase == "preview" else "operator disconnected"
                )
            if reply.get("yielding") and phase == "preview":
                event("yield", reason=reply["yielding"])
                return
            cmd = reply.get("command")
            if cmd:
                break
        if (
            cmd["attempt"] != binding["attempt_id"]
            or cmd["sequence"] != seq + 1
            or not 0 < cmd["expires_ms"] - time.time_ns() // 1000000 <= 1000
        ):
            raise ValueError("stale control")
        seq += 1
        kind = cmd["kind"]
        if phase == "preview" and kind == "start":
            phase = "recording"
            stop_at = now + seconds
        elif phase == "recording" and kind == "finish" and steps:
            phase = "sealed"
            reason = "operator_stop"
        elif phase == "recording" and kind == "step":
            action = cmd["action"]
            if len(action) != 7 or not all(-1 <= v <= 1 for v in action):
                raise ValueError("invalid control")
            image, done = yield action
            steps += 1
            if done:
                reason = "success"
            elif steps >= limit:
                reason = "step_limit"
            elif clock() >= stop_at:
                reason = "time_limit"
            if reason:
                phase = "sealed"
        else:
            raise ValueError("invalid recording transition")
        deadline = clock() + 5


def capture(root, task, recipe, exchange):
    import h5py
    import imageio
    import numpy as np
    from libero.libero import benchmark
    from libero.libero.envs import OffScreenRenderEnv
    from OpenGL import GL
    from robosuite.wrappers import DataCollectionWrapper

    suite = benchmark.get_benchmark_dict()["libero_spatial"](task_order_index=0)
    bddl = suite.get_task_bddl_file_path(0)
    config = task["config"]
    work = config["work"][0]
    if (
        suite.get_task(0).name != recipe["task"]
        or digest(Path(bddl).read_bytes()) != config["task"]["sha256"]
        or work["instruction"] != suite.get_task(0).language
    ):
        raise ValueError("unmatched scene")
    # The upstream module imports keyboard utilities even for the HDF5 writer.
    os.environ["PYNPUT_BACKEND"] = "dummy"
    sys.path.insert(0, "/app/third_party/libero/scripts")
    import collect_demonstration as upstream

    env = OffScreenRenderEnv(
        bddl_file_name=bddl,
        camera_heights=256,
        camera_widths=256,
        control_freq=20,
        ignore_done=True,
        reward_shaping=True,
    )
    name = work["work_id"]
    limit = recipe["limit"]
    raw = root / "raw"
    wrapper = DataCollectionWrapper(env.env, str(raw), flush_freq=limit + 1)
    actions = []
    times = []
    successes = []
    states = []
    held = 0
    try:
        env.seed(recipe["seed"])
        env.reset()
        # Compile the first controller step before accepting input, outside the recorder.
        env.step([0, 0, 0, 0, 0, 0, -1])
        env.seed(recipe["seed"])
        env.reset()
        initial = suite.get_task_init_states(0)[0]
        env.set_init_state(initial)
        wrapper._start_new_episode()
        obs = observe(env.set_init_state(initial))
        if b"NVIDIA" not in GL.glGetString(GL.GL_RENDERER):
            raise RuntimeError("expected GPU rendering")
        event("ready")
        controls = commands(
            task["binding"], exchange, obs["image"], limit, recipe["recording_seconds"]
        )
        with imageio.get_writer(
            str(root / (name + ".mp4")), fps=20, codec="libx264", pixelformat="yuv420p"
        ) as video:
            action = next(controls, None)
            if action is None:
                return None
            while True:
                np.savez(root / f"frame-0-{len(actions)}.npz", **obs)
                video.append_data(obs["image"])
                times.append(round(env.sim.data.time * 1e9))
                states.append(env.get_sim_state())
                actions.append(action)
                after, _, _, _ = wrapper.step(action)
                success = env.check_success()
                successes.append(bool(success))
                obs = observe(after)
                held = held + 1 if success else 0
                try:
                    action = controls.send((obs["image"], held >= 11))
                except StopIteration as end:
                    reason = end.value
                    break
        times.append(round(env.sim.data.time * 1e9))
        np.savez(root / f"frame-0-{len(actions)}.npz", **obs)
        env_info = json.dumps(
            {
                "robots": ["Panda"],
                "controller_configs": upstream.load_controller_config(
                    default_controller="OSC_POSE"
                ),
            }
        )
    finally:
        wrapper.close()
    upstream.problem_info = upstream.BDDLUtils.get_problem_info(bddl)
    upstream.gather_demonstrations_as_hdf5(
        str(raw), str(root), env_info, SimpleNamespace(bddl_file=bddl)
    )
    native = root / (name + ".hdf5")
    (root / "demo.hdf5").rename(native)
    with h5py.File(native, "r") as db:
        demo = db["data/demo_1"]
        np.testing.assert_array_equal(demo["actions"][:], actions)
        np.testing.assert_allclose(demo["states"][:], states, rtol=0, atol=1e-10)
    np.savez(root / (name + ".npz"), actions=actions, ns=times, native_success=successes)
    return dict(
        steps=len(actions),
        success=held >= 11,
        engine_done=False,
        reason=reason,
        success_steps=sum(successes),
    )
