"""One local OpenPI server per assigned LIBERO Pod."""

import json
import os
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

from workers.common.device import admit
from workers.common.session import (
    PORT,
    assignment,
    digest,
    event,
    receive,
    request,
    send,
)


def load():
    import numpy as np

    cache = Path(os.environ["OPENPI_DATA_HOME"]) / "big_vision"
    cache.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(
        "/inputs/tokenizer/paligemma_tokenizer.model", cache / "paligemma_tokenizer.model"
    )
    import jax
    from openpi.policies import policy_config
    from openpi.training import config

    cfg = config.get_config("pi05_libero")
    if (
        jax.__version__ != "0.5.3"
        or len(jax.devices("gpu")) != 1
        or cfg.model.action_horizon != 10
        or str(cfg.model.dtype) != "bfloat16"
        or cfg.model.action_dim != 32
        or os.environ["XLA_PYTHON_CLIENT_MEM_FRACTION"] != "0.4"
        or os.environ["XLA_PYTHON_CLIENT_PREALLOCATE"] != "true"
        or os.environ["XLA_FLAGS"] != "--xla_gpu_autotune_level=0"
    ):
        raise RuntimeError("unverified inference configuration")
    policy = policy_config.create_trained_policy(cfg, "/inputs/libero")
    # This pinned OpenPI revision exposes the pre-transform tensor here.
    transform = policy._output_transform
    stats = json.loads(
        Path("/inputs/libero/assets/physical-intelligence/libero/norm_stats.json").read_bytes()
    )
    bounds = stats["norm_stats"]["actions"]
    lo, hi = (np.asarray(bounds[k]) for k in ("q01", "q99"))

    def checked(output):
        raw = output["actions"].astype(np.float32)
        if raw.shape != (10, 32) or not np.isfinite(raw).all():
            raise ValueError("invalid raw actions")
        result = transform(output)
        expected = (raw[:, :7] + 1) / 2 * (hi - lo + 1e-6) + lo
        np.testing.assert_allclose(result["actions"], expected, atol=1e-5, rtol=1e-5)
        return result

    policy._output_transform = checked
    event("loaded", jax=jax.__version__, precision=str(cfg.model.dtype))

    def infer(obs, noise=None):
        for name in ("observation/image", "observation/wrist_image"):
            if obs[name].shape != (224, 224, 3) or obs[name].dtype != np.uint8:
                raise ValueError("invalid camera")
        if (
            obs["observation/state"].shape != (8,)
            or not np.isfinite(obs["observation/state"]).all()
        ):
            raise ValueError("invalid state")
        commands = policy.infer(obs, noise=noise)["actions"]
        if commands.shape != (10, 7) or not np.isfinite(commands).all():
            raise ValueError("invalid action")
        return commands

    return infer


def convert(extra):
    subprocess.run(
        [sys.executable, "-m", "workers.data.libero"],
        check=True,
        env={**os.environ, "CUDA_VISIBLE_DEVICES": "", "JAX_PLATFORMS": "cpu", **extra},
        timeout=180,
    )


def rollout(stream, task, infer):
    from openpi_client import msgpack_numpy

    from contracts.execution import ActionChunk, Assignment, Observation

    active = Assignment.model_validate_json(json.dumps(task))
    position = int(os.environ.get("WORK_INDEX", 0))
    split = "WORK_INDEX" in os.environ
    work = iter(active.config.work[position:])
    index = 0
    item = None
    reset = None
    while True:
        data = receive(stream)
        if split and data.startswith(b"batch "):
            _, at, steps = data.split()
            if not item or int(at) != position or not index - 5 < int(steps) <= index:
                raise ValueError("roles disagree on batch")
            record = json.loads(
                (Path("/out") / os.environ["POD_UID"] / (item.work_id + ".json")).read_bytes()
            )
            if (record["steps"], record["reset_id"]) != (int(steps), reset):
                raise ValueError("incorrect native boundary")
            convert({"BATCH_INDEX": str(position)})
            position += 1
            if position == len(active.config.work):
                send(stream, b"committed")
                break
            state = request("/boundary")
            if (
                state["next"] != active.config.work[position].work_id
                or state["attempt"] != active.binding.attempt_id
            ):
                raise ValueError("stale resume cursor")
            if state["yielding"]:
                event("yield", reason=state["yielding"])
                send(stream, b"committed")
                break
            item = None
            send(stream, b"continue")
            continue
        if not split and data == b"finish":
            break
        query = Observation.model_validate_json(data)
        cursor = query.cursor
        if cursor.step == 0:
            if split and item is not None:
                raise ValueError("missing checkpoint")
            item = next(work)
            if cursor.reset_id == reset:
                raise ValueError("reset reused")
            index = 0
            reset = cursor.reset_id
        if (
            not item
            or query.binding != active.binding
            or cursor.work_id != item.work_id
            or cursor.step != index
            or reset != cursor.reset_id
        ):
            raise ValueError("stale observation")
        payload = receive(stream)
        if digest(payload) != query.payload_sha256:
            raise ValueError("changed observation")
        obs = msgpack_numpy.unpackb(payload)
        if obs["prompt"] != item.instruction:
            raise ValueError("wrong instruction")
        begin = time.monotonic()
        if split:
            import numpy as np

            rng = np.random.Generator(np.random.PCG64([item.seed, position, index]))
            actions = infer(obs, noise=rng.standard_normal((10, 32), dtype=np.float32))
        else:
            actions = infer(obs)
        response = ActionChunk(
            schema_version="execution/1",
            kind="actions",
            binding=active.binding,
            cursor=cursor,
            observation_sha256=query.payload_sha256,
            actions=tuple(tuple(row) for row in actions.tolist()),
        )
        response.check_response(active, query)
        send(stream, response.canonical_bytes())
        event("forward", step=index, seconds=time.monotonic() - begin, work=item.work_id)
        index += 5
    if not item or (not split and next(work, None) is not None):
        raise ValueError("missing episodes")


def serve(stream, task, infer):
    rollout(stream, task, infer)
    if "WORK_INDEX" not in os.environ:
        convert({})
        send(stream, b"committed")
    if receive(stream) != b"stop":
        raise ValueError("missing shutdown")
    event("closed")


def main():
    task, _ = assignment()
    admit(False)
    event("loading")
    predict = load()
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", PORT))
        listener.listen(1)
        listener.settimeout(90)
        event("ready")
        channel, _ = listener.accept()
        with channel:
            channel.settimeout(180)
            serve(channel, task, predict)


if __name__ == "__main__":
    main()
