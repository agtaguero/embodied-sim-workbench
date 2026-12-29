"""Isolated single-GPU timing probe. No service credentials or result publication."""

import json
import os
import random
import socket
import sys
from pathlib import Path
from time import perf_counter

from workers.common.device import admit
from workers.common.session import (
    PORT,
    canonical,
    connect,
    digest,
    event,
    receive,
    send,
)


def manifest(config, root):
    """Run on the control host. Pin each BDDL and initial-state file in native order."""
    from workbench.benchmarks.libero_tasks import (
        LIBERO_COMMIT,
        LIBERO_TASKS,
        OPENPI_LIMITS,
    )

    rows = []
    for suite, names in LIBERO_TASKS.items():
        for index, name in enumerate(names):
            bddl = root / "bddl_files" / suite / (name + ".bddl")
            initial = root / "init_files" / suite / (name + ".pruned_init")
            rows.append(
                dict(
                    suite=suite,
                    index=index,
                    name=name,
                    limit=OPENPI_LIMITS[suite],
                    bddl=digest(bddl.read_bytes()),
                    initial=digest(initial.read_bytes()),
                )
            )
    return dict(revision=LIBERO_COMMIT, config=config, tasks=rows, seed=7, state=0)


def assignment(plan, row, prompt, ordinal):
    def version(key, sha):
        return {"version_id": key + "-" + sha[:24], "sha256": sha}

    item = dict(
        work_id=f"sample-{ordinal:02d}",
        seed=plan["seed"],
        instruction=prompt,
        initial_condition=version("initial", row["initial"]),
    )
    config = dict(
        plan["config"],
        work=[item],
        task=version("task", row["bddl"]),
        protocol=version("sample", digest(canonical(plan))),
    )
    uid = os.environ["POD_UID"]
    binding = dict(
        project_id="isolated",
        run_id=item["work_id"],
        attempt_id=uid,
        pod_uid=uid,
        config_sha256=digest(canonical(config)),
    )
    return dict(schema_version="execution/1", kind="task", binding=binding, config=config)


def policy(plan):
    from workers.policies.pi05 import load, rollout

    predict = load()
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", PORT))
        listener.listen(1)
        listener.settimeout(120)
        channel, _ = listener.accept()
        with channel:
            channel.settimeout(150)
            for ordinal, row in enumerate(plan["tasks"]):
                prompt = receive(channel).decode()
                task = assignment(plan, row, prompt, ordinal)
                calls = []

                def timed(obs, calls=calls, ordinal=ordinal):
                    import numpy as np

                    rng = np.random.Generator(
                        np.random.PCG64([plan["seed"], ordinal, len(calls) * 5])
                    )
                    start = perf_counter()
                    result = predict(obs, noise=rng.standard_normal((10, 32), dtype=np.float32))
                    calls.append(perf_counter() - start)
                    return result

                rollout(channel, task, timed)
                send(channel, canonical(calls))
            if receive(channel) != b"stop":
                raise RuntimeError("missing final boundary")


def simulation(plan, started):
    import numpy as np
    from examples.libero import main as upstream
    from libero.libero import benchmark
    from OpenGL import GL

    from workers.benchmarks.libero import episode

    root = Path("/out")
    suites = benchmark.get_benchmark_dict()
    with connect() as stream:
        stream.settimeout(180)
        cold = perf_counter() - started
        for ordinal, row in enumerate(plan["tasks"]):
            begin = perf_counter()
            seed = plan["seed"]
            random.seed(seed)
            np.random.seed(seed)
            suite = suites[row["suite"]](task_order_index=0)
            native = suite.get_task(row["index"])
            if native.name != row["name"]:
                raise ValueError("unexpected suite or order")
            states = suite.get_task_init_states(row["index"])
            env, prompt = upstream._get_libero_env(native, 256, seed)
            try:
                if env.env.control_freq != 20 or b"NVIDIA" not in GL.glGetString(GL.GL_RENDERER):
                    raise RuntimeError("unexpected device or frequency")
                task = assignment(plan, row, prompt, ordinal)
                item = task["config"]["work"][0]
                send(stream, prompt.encode())
                timing = {}
                episode(
                    stream,
                    task,
                    item,
                    ordinal,
                    False,
                    env,
                    states[plan["state"]],
                    root,
                    limit=row["limit"],
                    timing=timing,
                )
                send(stream, b"finish")
                calls = json.loads(receive(stream))
            finally:
                env.close()
            wall = perf_counter() - begin
            record = dict(
                work=item["work_id"],
                wall=wall,
                calls=calls,
                **timing,
                states=len(states),
                binding=task["binding"]["config_sha256"],
            )
            (root / (item["work_id"] + ".timing")).write_bytes(canonical(record))
            event("sample", suite=row["suite"], index=row["index"], seconds=wall)
        send(stream, b"stop")
    (root / "completed.json").write_bytes(
        canonical(dict(cold=cold, manifest=digest(canonical(plan)), pod=os.environ["POD_UID"]))
    )


if __name__ == "__main__":
    role = sys.argv[1]
    if role == "manifest":
        source = json.loads(Path(sys.argv[2]).read_bytes())
        print(json.dumps(manifest(source, Path(sys.argv[3]))))
    else:
        start = perf_counter()
        sample = json.loads(Path("/code/profile.json").read_bytes())
        admit(role == "benchmark")
        if role == "benchmark":
            simulation(sample, start)
        elif role == "policy":
            policy(sample)
        else:
            raise ValueError("unknown role")
