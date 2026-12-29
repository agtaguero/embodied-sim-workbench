"""LIBERO f78abd68 standalone success-rate protocol with OpenPI Pi 0.5 controls."""

import io
import multiprocessing
import re
from contextlib import ExitStack, closing
from functools import partial
from pathlib import Path
from time import perf_counter

from workers.benchmarks.libero import policy_input
from workers.common.session import canonical, digest, event

# SHA-256 of canonical [(task, BDDL SHA-256, initial-state SHA-256), ...] in
# native order 0. Old torch.load accepts pickle, so verify the pinned bytes
# before reading a tensor and never deserialize a path from the request.
SUITES = {
    "libero_spatial": "4ea6b90bdc2130949c4d8859ffcf4b609cac1cdae08d969a4ec511ee59e043fd",
    "libero_object": "bc69ed749cbec76499bf9186ab9abf06ea5d1ba022b9d508d3cba931f1142678",
    "libero_goal": "44b9261eb1ee70b251fbf8e6f5533051dc2fd445e3d6b10dfce585d508995a32",
    "libero_10": "a75c9d0cff7892b7f6d227a80fae1daf1e03512bf25c86f5a7709b7146f8ce96",
}


def configure_processes():
    # Importing LIBERO creates an EGL display in the parent. The simulator must
    # open its own driver context, including for single-slot SubprocVectorEnv.
    method = multiprocessing.get_start_method(allow_none=True)
    if method is None:
        multiprocessing.set_start_method("spawn")
    elif method != "spawn":
        raise RuntimeError("standalone LIBERO requires spawn before EGL initialization")


def _task(group, name):
    import numpy as np
    import torch
    from libero.libero import benchmark, get_libero_path

    suite = benchmark.get_benchmark_dict()[group](task_order_index=0)
    bddls = Path(get_libero_path("bddl_files"))
    initial = Path(get_libero_path("init_states"))
    inputs = {}
    hashes = []
    for index, task_name in enumerate(suite.get_task_names()):
        task = suite.get_task(index)
        bddl = bddls / task.problem_folder / task.bddl_file
        states = initial / task.problem_folder / task.init_states_file
        if any(p.resolve() != p or not p.is_file() for p in (bddl, states)):
            raise ValueError("missing or indirect LIBERO input")
        data = states.read_bytes()
        hashes.append((task_name, digest(bddl.read_bytes()), digest(data)))
        inputs[task_name] = bddl, data, task.language
    if digest(canonical(hashes)) != SUITES[group] or name not in inputs:
        raise ValueError("unknown LIBERO task or modified BDDL or initial states")
    bddl, data, instruction = inputs[name]
    states = torch.load(io.BytesIO(data), map_location="cpu")
    if states.ndim != 2 or len(states) < 20 or not np.isfinite(states[:20]).all():
        raise ValueError("invalid LIBERO initial states")
    return bddl, states, instruction


def _environment(bddl):
    import numpy as np
    from libero.libero.envs import OffScreenRenderEnv
    from OpenGL import GL

    class Measured(OffScreenRenderEnv):
        def step(self, action):
            obs, reward, done, info = super().step(action)
            if self.env.control_freq != 20:
                raise ValueError("unexpected LIBERO control rate")
            gripper = self.robots[0].gripper.current_action
            if not np.all(np.abs(gripper) <= 1):
                raise ValueError("invalid native LIBERO gripper target")
            info.update(
                clock_ns=round(self.sim.data.time * 1e9),
                engine_done=bool(self.env.done),
                gripper=(float(np.min(gripper)), float(np.max(gripper))),
                renderer=GL.glGetString(GL.GL_RENDERER).decode(),
            )
            return obs, reward, done, info

    return Measured(bddl_file_name=str(bddl), camera_heights=128, camera_widths=128)


def _frame(obs):
    import numpy as np
    from examples.libero.main import _quat2axisangle

    def camera(key):
        rgb = obs[key]
        if rgb.shape != (128, 128, 3) or rgb.dtype != np.uint8 or rgb.std() <= 1:
            raise ValueError("invalid LIBERO evaluation camera")
        return np.ascontiguousarray(rgb[::-1, ::-1])

    state = np.concatenate(
        [
            obs["robot0_eef_pos"],
            _quat2axisangle(obs["robot0_eef_quat"].copy()),
            obs["robot0_gripper_qpos"],
        ]
    )
    if state.shape != (8,) or not np.isfinite(state).all():
        raise ValueError("invalid LIBERO state")
    return dict(
        state=state,
        image=camera("agentview_image"),
        wrist_image=camera("robot0_eye_in_hand_image"),
    )


class _Episode:
    def __init__(self, case, instruction, directory, retain, initial, decision):
        import imageio
        import numpy as np

        before = perf_counter()
        self.case = case
        self.instruction = instruction
        self.plan = []
        self.actions = []
        self.states = []
        self.ns = []
        self.grippers = []
        self.requests = 0
        self.first_ns = round(initial[0] * 1e9)
        self.initial_sha256 = digest(initial.tobytes())
        self.decision = _frame(decision)
        name = case["work_id"]
        self.raw = directory / (name + ".raw") if retain else None
        if self.raw:
            self.raw.mkdir()
            np.savez_compressed(
                self.raw / "initial.npz",
                sim_state=initial,
                ns=self.first_ns,
                **self.decision,
            )
        self.video = directory / (name + ".mp4")
        self.writer = imageio.get_writer(
            str(self.video),
            fps=30,
            codec="libx264",
            pixelformat="yuv420p",
            ffmpeg_params=["-threads", "1"],
        )
        self.recording = perf_counter() - before

    def close(self):
        if self.writer:
            self.writer.close()
            self.writer = None

    def observe(self, obs, info):
        import numpy as np

        ns = info["clock_ns"]
        expected = self.ns[-1] + 50_000_000 if self.ns else self.first_ns + 250_000_000
        if ns != expected:
            raise ValueError("discontinuous LIBERO simulation clock")
        self.frame = _frame(obs)
        before = perf_counter()
        if self.ns:
            # VideoWriter.append_obs records the post-step image flipped vertically.
            # Stop this file at native done instead of padding to the slowest worker.
            self.writer.append_data(obs["agentview_image"][::-1])
            self.grippers.append(info["gripper"])
        if self.raw:
            np.savez_compressed(
                self.raw / f"frame-{len(self.ns)}.npz",
                image=self.frame["image"],
                wrist_image=self.frame["wrist_image"],
            )
        self.states.append(self.frame["state"])
        self.ns.append(ns)
        self.recording += perf_counter() - before

    def next_action(self, infer):
        import numpy as np

        if not self.plan:
            # evaluate.py discards all five settling returns. Only the *first*
            # inference uses the old observation returned by set_init_state.
            frame = self.frame if self.requests else self.decision
            chunk = np.asarray(infer(self.case, policy_input(frame, self.instruction)))
            if chunk.shape != (10, 7) or chunk.dtype.kind != "f" or not np.isfinite(chunk).all():
                raise ValueError("invalid LIBERO action chunk")
            self.plan.extend(chunk[:5].copy())
            self.requests += 1
        command = self.plan.pop(0)
        self.actions.append(command)
        return command

    def finish(self, success, reward, info, start, startup, reset):
        import numpy as np

        before = perf_counter()
        self.close()
        actions = np.stack(self.actions)
        steps = len(actions)
        if len(self.states) != steps + 1 or not self.video.stat().st_size:
            raise ValueError("incomplete LIBERO recording")
        if self.raw:
            np.savez(
                self.raw / "arrays.npz",
                ns=np.asarray(self.ns, np.int64),
                state=np.stack(self.states),
                actions=actions,
            )
        self.recording += perf_counter() - before
        return dict(
            steps=steps,
            success=bool(success),
            score=float(success),
            reward=float(reward),
            engine_done=info["engine_done"],
            instruction=self.instruction,
            renderer=info["renderer"],
            initial_sha256=self.initial_sha256,
            native_seed=self.case["seed"] + self.case["index"],
            first_decision_ns=self.first_ns,
            settled_ns=self.ns[0],
            frame_count=steps,
            observation_count=steps + 1,
            requests=self.requests,
            replan_steps=5,
            remaining_actions_discarded=len(self.plan),
            gripper_outside=int(np.sum(np.abs(actions[:, 6]) > 1.00001)),
            native_gripper_bounds=[
                float(np.min(self.grippers)),
                float(np.max(self.grippers)),
            ],
            timing=dict(
                seconds=perf_counter() - start,
                startup=startup,
                reset=reset,
                recording=self.recording,
            ),
        )


def _validate(cases, retain):
    first = cases[0]
    ids = set()
    for case in cases:
        name = case["work_id"]
        if (
            case["group"] not in SUITES
            or any(case[k] != first[k] for k in ("group", "task", "weights"))
            or type(case["seed"]) is not int
            or case["seed"] != 7
            or type(case["index"]) is not int
            or not 0 <= case["index"] < 20
            or type(case["max_steps"]) is not int
            or case["max_steps"] != 600
            or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", name)
            or name in ids
        ):
            raise ValueError("invalid standalone LIBERO case")
        ids.add(name)
    if isinstance(retain, bool):
        return ids if retain else set()
    if not isinstance(retain, (set, frozenset)) or not retain <= ids:
        raise ValueError("invalid LIBERO retention selection")
    return retain


def _step(env, commands, active):
    import numpy as np

    # This is the synchronous vector API. Replies are dense in the requested
    # order even when the remaining environment IDs are no longer contiguous.
    obs, rewards, done, infos = env.step(commands, id=active)
    if any(len(items) != len(active) for items in (obs, rewards, done, infos)):
        raise ValueError("incomplete vector environment reply")
    for j, slot in enumerate(active):
        if (
            type(infos[j]["env_id"]) is not int
            or infos[j]["env_id"] != slot
            or not isinstance(done[j], (bool, np.bool_))
            or not np.isfinite(rewards[j])
            or infos[j]["engine_done"]
        ):
            raise ValueError("invalid vector environment reply")
    return obs, rewards, done, infos


def _run(cases, infer, directory, retain):
    import numpy as np

    selected = _validate(cases, retain)
    started = perf_counter()
    first = cases[0]
    # Load torch before the GL environment to avoid a native teardown crash on CPU.
    bddl, states, prompt = _task(first["group"], first["task"])
    from libero.libero.envs import SubprocVectorEnv

    count = len(cases)
    indices = [c["index"] for c in cases]
    with ExitStack() as files:
        env = files.enter_context(closing(SubprocVectorEnv([partial(_environment, bddl)] * count)))
        start = perf_counter()
        startup = start - started
        env.reset()
        env.seed(first["seed"] + indices[0])
        initial = states[indices]
        decision = env.set_init_state(initial)
        if len(decision) != count:
            raise ValueError("missing initial observation")
        active = list(range(count))
        for tick in range(1, 6):
            settled, _, _, info = _step(env, np.zeros((count, 7)), active)
            if any(
                info[i]["clock_ns"] != round(initial[i, 0] * 1e9) + tick * 50_000_000
                for i in active
            ):
                raise ValueError("discontinuous LIBERO settling clock")
        reset = perf_counter() - start
        episodes = []
        for i, case in enumerate(cases):
            episode = _Episode(
                case,
                prompt,
                Path(directory),
                case["work_id"] in selected,
                initial[i],
                decision[i],
            )
            files.callback(episode.close)
            episode.observe(settled[i], info[i])
            episodes.append(episode)
        results = [None] * count
        for step in range(1, first["max_steps"] + 1):
            commands = np.stack([episodes[i].next_action(infer) for i in active])
            obs, rewards, done, infos = _step(env, commands, active)
            remaining = []
            for j, i in enumerate(active):
                episode = episodes[i]
                episode.observe(obs[j], infos[j])
                if step == 1:
                    event("first-action", index=indices[i])
                if done[j] or step == first["max_steps"]:
                    results[i] = episode.finish(
                        done[j], rewards[j], infos[j], start, startup, reset
                    )
                else:
                    remaining.append(i)
            active = remaining
            if not active:
                break
        return results


def run(case, infer, directory, *, retain=False):
    """Sample one state with infer(obs), using its native vector slot's seed."""
    return _run([case], lambda _, obs: infer(obs), directory, retain)[0]


def run_vector(cases, infer, directory, *, retain=False):
    """Run one task's slots 0–19. Call infer(case, obs) serially, returning results in slot order.

    retain is a bool or a set of work IDs. Clocks run from the selected simulator
    state, including the 250 ms settling period before the first applied action.
    """
    if [case["index"] for case in cases] != list(range(20)):
        raise ValueError("standalone LIBERO requires slots 0 through 19 in order")
    return _run(cases, infer, directory, retain)
