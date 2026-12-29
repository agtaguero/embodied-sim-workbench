"""Bounded tensor frames over the Pod loopback. Neither endpoint accepts arbitrary types."""

import json

import numpy as np

from workers.common.session import canonical, digest, receive, send


def case_for(task, index, start_seed=None):
    cfg = task["config"]
    plan = cfg["evaluation"]
    if type(index) is not int or not 0 <= index < len(cfg["work"]):
        raise ValueError("invalid native episode index")
    item = cfg["work"][index]
    case = dict(
        plan["scenario"],
        index=index,
        work_id=item["work_id"],
        weights=cfg["policy"]["weights"]["sha256"],
    )
    if plan["benchmark"] == "robotwin":
        if (
            type(start_seed) is not int
            or not 100000 + index <= start_seed < 105000
            or (index == 0 and start_seed != 100000)
        ):
            raise ValueError("invalid RoboTwin seed cursor")
        case["start_seed"] = start_seed
    return case


def shape(key):
    if key in ("robotwin", "robodojo"):
        size = (240, 320, 3) if key == "robotwin" else (480, 640, 3)
        return {
            "state": (14,),
            **dict.fromkeys(("cam_high", "cam_left_wrist", "cam_right_wrist"), size),
        }
    if key not in ("libero", "robocasa"):
        raise ValueError("unknown observation layout")
    names = ("image", "wrist_image") if key == "libero" else ("image", "wrist_image", "right_image")
    return {
        "observation/state": (8 if key == "libero" else 16,),
        **{"observation/" + n: (224, 224, 3) for n in names},
    }


def query(stream, task, index, step, obs, *, on_ready=None):
    cfg = task["config"]
    provider = cfg["evaluation"]["benchmark"]
    layout = shape(provider)
    if (
        set(obs) != {"prompt", *layout}
        or not isinstance(obs["prompt"], str)
        or not obs["prompt"].strip()
    ):
        raise ValueError("incomplete observation")
    frames = []
    for key, dims in layout.items():
        a = np.asarray(obs[key])
        if (
            a.shape != dims
            or (len(dims) == 1 and (a.dtype.kind != "f" or not np.isfinite(a).all()))
            or (len(dims) == 3 and a.dtype != np.uint8)
        ):
            raise ValueError("invalid observation tensor")
        frames.append(
            a.astype("<f8" if provider == "libero" else "<f4", copy=False).tobytes()
            if len(dims) == 1
            else a.tobytes()
        )
    header = canonical(
        dict(
            kind="observation",
            binding=task["binding"],
            index=index,
            step=step,
            prompt=obs["prompt"],
            frames=[digest(data) for data in frames],
        )
    )
    if len(header) > 65536:
        raise ValueError("oversize observation header")
    # Report this role's readiness only once there is a complete native input,
    # before waiting on the peer's model load or its first compiled inference.
    if on_ready is not None:
        on_ready()
    send(stream, header)
    for data in frames:
        send(stream, data)
    reply = json.loads(receive(stream))
    if not isinstance(reply, dict) or set(reply) != {"observation", "actions"}:
        raise ValueError("malformed policy response")
    actions = np.asarray(reply["actions"])
    if (
        reply["observation"] != digest(header)
        or actions.dtype.kind != "f"
        or actions.shape != (cfg["policy"]["horizon"], len(cfg["layout"]["actions"]))
        or not np.isfinite(actions).all()
    ):
        raise ValueError("wrong policy response")
    return actions


def decode(stream, provider, header):
    fields = shape(provider)
    prompt = header["prompt"]
    if (
        not isinstance(prompt, str)
        or not prompt.strip()
        or not isinstance(header["frames"], list)
        or len(header["frames"]) != len(fields)
    ):
        raise ValueError("invalid native input")
    obs = {"prompt": prompt}
    for i, (key, dims) in enumerate(fields.items()):
        expected = header["frames"][i]
        raw = receive(stream)
        if digest(raw) != expected:
            raise ValueError("changed observation bytes")
        a = np.frombuffer(
            raw, dtype=("<f8" if provider == "libero" else "<f4") if len(dims) == 1 else np.uint8
        ).reshape(dims)
        if not np.isfinite(a).all():
            raise ValueError("non-finite observation")
        obs[key] = a
    return obs
