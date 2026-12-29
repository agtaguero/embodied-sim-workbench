"""One assigned model and one local peer. Commit each resumable prefix before yielding."""

import json
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import numpy as np

from contracts.execution import Assignment
from workers.common.device import admit
from workers.common.evaluation import case_for, decode
from workers.common.session import (
    PORT,
    assignment,
    canonical,
    digest,
    event,
    receive,
    request,
    send,
)


def load(provider, case):
    if provider == "libero":
        from workers.policies.pi05 import load as create

        return create()
    if provider == "robotwin":
        from workers.policies.robotwin import load as create
    elif provider == "robocasa":
        from workers.policies.robocasa import load as create
    elif provider == "robodojo":
        from workers.policies.robodojo import load as create
    else:
        raise ValueError("unsupported evaluation policy")
    return create(case)


def commit(task, first):
    subprocess.run(
        [sys.executable, "-m", "workers.data.evaluation"],
        check=True,
        env={
            **os.environ,
            "CUDA_VISIBLE_DEVICES": "",
            "JAX_PLATFORMS": "cpu",
            "BATCH_INDEX": str(first),
        },
        timeout=900,
        input=canonical(task),
    )


def serve(stream, task, root, infer, first, seed, publish=commit):
    active = Assignment.model_validate_json(canonical(task))
    plan = active.config.evaluation
    provider = plan.benchmark
    stride = 50 if provider in ("robotwin", "robodojo") else 5
    total = len(active.config.work)
    horizon = active.config.policy.horizon
    if not 0 <= first < total or (plan.vectorized and first):
        raise ValueError("unexpected evaluation cursor")
    for start in range(first, total, total if plan.vectorized else 1):
        stop = total if plan.vectorized else start + 1
        calls = dict.fromkeys(range(start, stop), 0)
        prompts = {}
        while True:
            raw = receive(stream)
            msg = json.loads(raw)
            if msg["binding"] != task["binding"]:
                raise ValueError("unbound observation")
            if msg["kind"] == "seal":
                if msg["start"] != start or len(msg["records"]) != len(calls):
                    raise ValueError("wrong batch position")
                for i, stamp in enumerate(msg["records"], start):
                    case = case_for(task, i, seed)
                    path = root / (case["work_id"] + ".json")
                    if path.resolve() != path:
                        raise ValueError("indirect native record")
                    content = path.read_bytes()
                    native = json.loads(content)
                    if (
                        not calls[i]
                        or digest(content) != stamp
                        or native["binding"] != task["binding"]
                        or native["case"] != case
                        or native["episode"] != i
                        or native["instruction"] != prompts[i]
                        or native["requests"] != calls[i]
                        or not (calls[i] - 1) * stride < native["steps"] <= calls[i] * stride
                    ):
                        raise ValueError("native and policy checkpoints disagree")
                    if provider == "robotwin":
                        seed = native["next_seed"]
                break
            i = msg["index"]
            if (
                msg["kind"] != "observation"
                or type(i) is not int
                or i not in calls
                or msg["step"] != calls[i] * stride
                or msg["step"] >= plan.scenario.max_steps
                or prompts.setdefault(i, msg["prompt"]) != msg["prompt"]
            ):
                raise ValueError("stale evaluation cursor")
            obs = decode(stream, provider, msg)
            rng = np.random.Generator(np.random.PCG64([plan.scenario.seed, i, msg["step"]]))
            started = time.monotonic()
            actions = np.asarray(
                infer(obs, noise=rng.standard_normal((horizon, 32), dtype=np.float32))
            )
            if (
                actions.shape != (horizon, len(active.config.layout.actions))
                or actions.dtype.kind != "f"
                or not np.isfinite(actions).all()
            ):
                raise ValueError("unusable policy response")
            send(stream, canonical(dict(observation=digest(raw), actions=actions.tolist())))
            calls[i] += 1
            event("forward", index=i, step=msg["step"], seconds=time.monotonic() - started)
        publish(task, start)
        if stop < total:
            state = request("/boundary")
            if (
                state["attempt"] != active.binding.attempt_id
                or state["next"] != active.config.work[stop].work_id
            ):
                raise ValueError("changed execution boundary")
            if not state["yielding"]:
                send(stream, b"continue")
                continue
            event("yield", reason=state["yielding"])
        send(stream, b"committed")
        if receive(stream) != b"stop":
            raise ValueError("missing shutdown")
        return


def main():
    task, _, seed = assignment(evaluation=True)
    admit(False)
    first = int(os.environ["WORK_INDEX"])
    provider = task["config"]["evaluation"]["benchmark"]
    with socket.socket() as server:
        server.bind(("127.0.0.1", PORT))
        server.listen(1)
        server.settimeout(120)
        peer, _ = server.accept()
        with peer:
            peer.settimeout(1200)
            event("loading", benchmark=provider)
            infer = load(provider, case_for(task, first, seed))
            event("ready", benchmark=provider)
            serve(peer, task, Path("/out") / os.environ["POD_UID"], infer, first, seed)
    event("closed")


if __name__ == "__main__":
    main()
