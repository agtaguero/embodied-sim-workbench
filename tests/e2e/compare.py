"""Check the live adapters against six frozen, independently generated upstream references.

Run once on the benchmark image and on two independent cold policy containers.
"""

import os
import random
from pathlib import Path

import numpy as np

from workers.common.device import memory
from workers.common.session import event

ROOT = Path("/obs")


def policy():
    from workers.policies.pi05 import load

    infer = load()
    noise = np.random.default_rng(7).standard_normal((10, 32)).astype(np.float32)
    with np.load(ROOT / "upstream.npz", allow_pickle=False) as refs:
        for key in ("obs", "s1", "s2", "s3", "s4", "s5"):
            with np.load(ROOT / (key + ".npz"), allow_pickle=False) as obs:
                inputs = {"observation/" + n: obs[n] for n in ("image", "wrist_image", "state")}
                inputs["prompt"] = str(obs["prompt"].item())
            output = [infer(inputs, noise=noise) for _ in range(4)]
            for actions in output:
                np.testing.assert_allclose(actions, refs[key], atol=1e-5, rtol=1e-5)
            event(
                "verified",
                key=key,
                error=float(np.max(np.abs(output - refs[key]))),
                free=memory()[1],
            )


def benchmark_frames():
    from examples.libero import main as example
    from libero.libero import benchmark
    from OpenGL import GL

    from workers.benchmarks.libero import observe, policy_input

    random.seed(7)
    np.random.seed(7)
    suite = benchmark.get_benchmark_dict()["libero_spatial"](task_order_index=0)

    def check(key, raw, prompt):
        inputs = policy_input(observe(raw), prompt)
        with np.load(ROOT / (key + ".npz"), allow_pickle=False) as ref:
            for name in ("image", "wrist_image", "state"):
                np.testing.assert_allclose(
                    inputs["observation/" + name], ref[name], atol=1e-5, rtol=1e-5
                )
            assert prompt == str(ref["prompt"].item())
        event("verified", key=key, free=memory()[1])

    for task, index, key in ((0, 0, "obs"), (0, 1, "s1"), (1, 0, "s4"), (2, 1, "s5")):
        env, prompt = example._get_libero_env(suite.get_task(task), 256, 7)
        try:
            assert b"NVIDIA" in GL.glGetString(GL.GL_RENDERER) and env.env.control_freq == 20
            env.reset()
            obs = env.set_init_state(suite.get_task_init_states(task)[index])
            for _ in range(10):
                obs, _, _, _ = env.step(example.LIBERO_DUMMY_ACTION)
            if task == 2:
                for _ in range(8):
                    obs, _, _, _ = env.step([0.0] * 6 + [1.0])
            check(key, obs, prompt)
            if key == "s1":
                for name, command in (("s2", 1.0), ("s3", -1.0)):
                    for _ in range(8):
                        obs, _, _, _ = env.step([0.0] * 6 + [command])
                    check(name, obs, prompt)
        finally:
            env.close()


if __name__ == "__main__":
    {"policy": policy, "sim": benchmark_frames}[os.environ["STAGE"]]()
