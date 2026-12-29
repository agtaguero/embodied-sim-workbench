"""RoboTwin 11702113 native batch evaluator, one selected ALOHA AgileX episode."""

import math
import os
import re
import sys
import threading
from pathlib import Path
from time import perf_counter
from types import SimpleNamespace

import numpy as np

from workers.benchmarks.joint_episode import CAMERAS, run_child, serve
from workers.common.session import event

IMAGE_SHAPE = (240, 320, 3)
INSTRUCTIONS = {"demo_clean": "seen", "demo_randomized": "unseen"}


def _start(case):
    index = case["index"]
    start = case.get("start_seed", 100000)
    if (
        not re.fullmatch(r"[a-z0-9_]+", case["task"])
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", case["work_id"])
        or case["group"] not in INSTRUCTIONS
        or type(index) is not int
        or not 0 <= index < 100
        or type(case["seed"]) is not int
        or case["seed"] != 0
        or type(start) is not int
        or start < 100000 + index
        or (index == 0 and start != 100000)
    ):
        raise ValueError("invalid RoboTwin task or seed cursor")
    return start


def _observation(obs):
    state = obs["state"]
    keys = (
        "left_arm_joint_state",
        "left_ee_joint_state",
        "right_arm_joint_state",
        "right_ee_joint_state",
    )
    arrays = [np.asarray(state[k], dtype=np.float32) for k in keys]
    if [a.shape for a in arrays] != [(6,), (1,), (6,), (1,)]:
        raise ValueError("incompatible ALOHA AgileX joint dimensions")
    values = np.concatenate(arrays)
    if not np.isfinite(values).all():
        raise ValueError("non-finite RoboTwin joint state")
    images = {k: obs["vision"]["cam_head" if k == "cam_high" else k]["color"] for k in CAMERAS}
    if any(x.dtype != np.uint8 or x.shape != IMAGE_SHAPE for x in images.values()):
        raise ValueError("invalid RoboTwin RGB frame")
    return dict(images, state=values, prompt=obs["instruction"])


class Episode:
    def __init__(self, native, env, case, infer, raw):
        self.native = native
        self.env = env
        self.case = case
        self.infer = infer
        self.raw = raw
        self.states = []
        self.actions = []
        self.ns = []
        self.grippers = []
        self.ticks = 0
        self.forward_count = 0
        self.recording = 0.0
        self.terminal = False
        if raw is not None:
            raw.mkdir()

    def reset(self):
        env = self.env
        if (
            self.states
            or env.step_lim != self.case["max_steps"]
            or not math.isclose(env.scene.timestep, 1 / 250, rel_tol=1e-6)
        ):
            raise ValueError("unexpected RoboTwin limit or physics rate")
        self.started = perf_counter()
        self.instruction = env.get_instruction()
        if not self.instruction or self.instruction == self.case["task"]:
            raise ValueError("RoboTwin instruction generation failed")
        self.encoder = env.eval_video_ffmpeg
        write = self.encoder.stdin.write
        finish_video = env._del_eval_video_ffmpeg
        step = env.scene.step
        self.take_action = env.take_action

        def record(data):
            before = perf_counter()
            size = write(data)
            self.recording += perf_counter() - before
            return size

        def finalize():
            before = perf_counter()
            finish_video()
            self.recording += perf_counter() - before

        def count_step():
            step()
            self.ticks += 1

        self.encoder.stdin.write = record
        env._del_eval_video_ffmpeg = finalize
        env.scene.step = count_step
        env.take_action = self._apply

    def _apply(self, action, action_type):
        env = self.env
        try:
            if (
                action_type != "qpos"
                or action.shape != (14,)
                or len(self.states) != len(self.actions) + 1
            ):
                raise ValueError("invalid RoboTwin joint action or observation order")
            self.take_action(action, action_type=action_type)
            self.actions.append(action)
            for side in ("left", "right"):
                joint = getattr(env.robot, side + "_gripper")[0][0]
                target = float(joint.get_drive_target()[0])
                lo, hi = getattr(env.robot, side + "_gripper_scale")
                if not lo - 1e-5 <= target <= hi + 1e-5:
                    raise ValueError("invalid native RoboTwin gripper target")
                self.grippers.append(target)
            if len(self.actions) == 1 and self.ticks:
                event("first-action", index=self.case["index"])
            if self.native.is_episode_end(env):
                final = env.now_obs if env.eval_success else env.get_obs()
                self.observe(
                    self.native.robotwin_obs_to_xpolicylab(
                        final, instruction=self.instruction, task_env=env
                    )
                )
                self.terminal = True
        except Exception as exc:
            # The upstream loop otherwise treats a renderer or controller error
            # after the first step as a normal unsuccessful rollout.
            raise self.native.PolicyEvaluationError(
                "RoboTwin controller or terminal readback failed"
            ) from exc

    def observe(self, obs):
        self.latest = _observation(obs)
        if self.latest["prompt"] != self.instruction or (
            self.ns and self.ns[-1] >= self.ticks * 4_000_000
        ):
            raise ValueError("inconsistent RoboTwin instruction or physics clock")
        if self.raw is not None:
            before = perf_counter()
            np.savez_compressed(
                self.raw / f"frame-{len(self.ns)}.npz",
                **{k: self.latest[k] for k in CAMERAS},
            )
            self.recording += perf_counter() - before
        self.ns.append(self.ticks * 4_000_000)
        self.states.append(self.latest["state"])

    def call(self, func_name, obs=None):
        if func_name == "reset":
            return self.reset()
        if func_name == "update_obs":
            return self.observe(obs)
        if (
            func_name != "get_action"
            or len(self.actions) != 50 * self.forward_count
            or len(self.states) != len(self.actions) + 1
        ):
            raise ValueError("unexpected RoboTwin policy call")
        chunk = self.infer(self.latest)
        if chunk.shape != (50, 14) or not np.isfinite(chunk).all():
            raise ValueError("invalid RoboTwin action chunk")
        self.forward_count += 1
        return chunk

    def finish(self, directory, result):
        steps = len(self.actions)
        success = result["success"]
        frames = steps + int(success)
        if (
            not self.terminal
            or len(self.states) != steps + 1
            or self.env.take_action_cnt != steps
            or self.encoder.returncode != 0
            or bool(self.env.eval_success) != success
        ):
            raise ValueError("incomplete RoboTwin rollout or video")
        video = directory / f"episode{self.case['index']}.mp4"
        import cv2

        reader = cv2.VideoCapture(str(video))
        try:
            if (
                int(reader.get(cv2.CAP_PROP_FRAME_COUNT)) != frames
                or reader.get(cv2.CAP_PROP_FPS) != 10
            ):
                raise ValueError("invalid native RoboTwin video")
        finally:
            reader.release()
        video.rename(directory / f"{self.case['work_id']}.mp4")
        actions = np.stack(self.actions)
        if self.raw is not None:
            before = perf_counter()
            np.savez(
                self.raw / "arrays.npz",
                ns=np.asarray(self.ns, np.int64),
                state=np.stack(self.states),
                actions=actions,
            )
            self.recording += perf_counter() - before
        commanded = actions[:, [6, 13]]
        return dict(
            steps=steps,
            success=success,
            score=float(success),
            instruction=self.instruction,
            replan_steps=50,
            remaining_actions_discarded=50 * self.forward_count - steps,
            frame_count=frames,
            observation_count=steps + 1,
            gripper_outside=int(np.sum((commanded < -1e-5) | (commanded > 1.00001))),
            native_gripper_bounds=[min(self.grippers), max(self.grippers)],
            physics_steps=self.ticks,
        )


def _simulate(case, infer, raw, directory, report):
    before = perf_counter()
    sys.path.insert(0, str(Path.cwd().parent))  # cuRobo is installed next to RoboTwin.
    import torch.multiprocessing as mp
    from scripts import eval_policy_xpolicylab as native

    mp.set_start_method("spawn", force=True)
    task = case["task"]
    group = case["group"]
    args, robot = native.load_task_args(
        dict(
            task_name=task,
            task_config=group,
            policy_name="Pi_05",
            ckpt_setting="RoboTwin-lerobot_v30-aloha_agilex-joint-0",
        )
    )
    instruction = native.resolve_eval_instruction({}, args)
    if instruction != INSTRUCTIONS[group] or robot != "aloha-agilex" or not args["eval_video_log"]:
        raise ValueError("unexpected RoboTwin evaluation profile")
    args.update(eval_mode=True, eval_video_save_dir=str(directory))
    env = native.class_decorator(task)
    episode = Episode(native, env, case, infer, raw)
    start = _start(case)
    counter = SimpleNamespace(value=case["index"])
    next_seed = SimpleNamespace(value=start)
    skipped = []
    setup = env.setup_demo
    reset = 0.0

    def timed_setup(**kwargs):
        nonlocal reset
        t = perf_counter()
        setup(**kwargs)
        reset = perf_counter() - t

    env.setup_demo = timed_setup
    initialized = perf_counter()
    for seed in range(start, 105000):
        result = native.run_one_batch_episode(
            0,
            seed - 100000,
            seed,
            task,
            env,
            args,
            episode,
            action_type="joint",
            frequency=30,
            expert_check=True,
            video_size="320x240",
            instruction_type=instruction,
            test_num=100,
            episode_counter=counter,
            next_seed=next_seed,
            admission_condition=threading.Condition(),
            stop_event=threading.Event(),
        )
        if result["type"] == "seed_skipped":
            skipped.append(dict(seed=seed, reason=result["reason"]))
            continue
        if (
            result["type"] != "episode_done"
            or result["seed"] != seed
            or result["episode_id"] != case["index"]
        ):
            raise ValueError("unexpected RoboTwin admission result")
        row = episode.finish(directory, result)
        row.update(
            native_seed=seed,
            next_seed=next_seed.value,
            skipped=skipped,
            instruction_type=instruction,
            timing=dict(
                startup=initialized - before,
                reset=reset,
                seconds=perf_counter() - initialized,
                recording=episode.recording,
                screening=episode.started - initialized - reset,
            ),
        )
        report(row)
        return
    raise RuntimeError("RoboTwin exhausted the native seed screening budget")


def run(case, infer, directory, *, retain=False):
    """Run one accepted episode, starting at 100000 for index 0.

    Later indices continue from the preceding result's next_seed via
    case.start_seed. A native failure video ends at its final action input,
    while success videos and retained observations include the terminal frame.
    """
    _start(case)
    root = Path(os.environ.get("ROBOTWIN_ROOT", "/app/robotwin"))
    return run_child(__name__, case, infer, directory, retain, IMAGE_SHAPE, root)


if __name__ == "__main__":
    serve(int(sys.argv[1]), _simulate)
