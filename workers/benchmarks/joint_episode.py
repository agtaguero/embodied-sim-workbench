"""Private parent/child transport for dual-arm simulators with process-wide state."""

import json
import os
import signal
import socket
import subprocess
import sys
from contextlib import suppress
from pathlib import Path

import numpy as np

from workers.common.session import canonical, receive, send

CAMERAS = ("cam_high", "cam_left_wrist", "cam_right_wrist")


def actions(stream, obs):
    state = obs["state"]
    if state.dtype != np.float32 or state.shape != (14,):
        raise ValueError("invalid joint state tensor")
    send(stream, canonical({"prompt": obs["prompt"]}))
    send(stream, state.astype("<f4", copy=False).tobytes())
    for camera in CAMERAS:
        image = obs[camera]
        if image.dtype != np.uint8 or image.ndim != 3 or image.shape[-1] != 3:
            raise ValueError("invalid joint image tensor")
        send(stream, image.tobytes())
    chunk = np.frombuffer(receive(stream), dtype="<f8").reshape(50, 14)
    if not np.isfinite(chunk).all():
        raise ValueError("non-finite dual-arm actions")
    return chunk


def handle(stream, infer, image_shape):
    while True:
        message = json.loads(receive(stream))
        if not isinstance(message, dict):
            raise ValueError("invalid simulator message")
        if set(message) == {"result"} and isinstance(message["result"], dict):
            return message["result"]
        prompt = message.get("prompt")
        if set(message) != {"prompt"} or not isinstance(prompt, str) or not prompt.strip():
            raise ValueError("invalid simulator instruction")
        state = np.frombuffer(receive(stream), "<f4").reshape(14)
        if not np.isfinite(state).all():
            raise ValueError("non-finite simulator state")
        obs = {"prompt": prompt, "state": state}
        for camera in CAMERAS:
            obs[camera] = np.frombuffer(receive(stream), np.uint8).reshape(image_shape)
        chunk = infer(obs)
        if chunk.shape != (50, 14) or chunk.dtype.kind != "f" or not np.isfinite(chunk).all():
            raise ValueError("invalid dual-arm joint actions")
        send(stream, chunk.astype("<f8", copy=False).tobytes())


def run_child(module, case, infer, directory, retain, image_shape, cwd):
    """Pass fixed-size, pickle-free arrays. Only return after the simulator exits cleanly."""
    parent, child = socket.socketpair()
    with parent, child:
        parent.settimeout(1200)  # Same inactivity limit as the policy connection.
        fd = child.fileno()
        cmd = [sys.executable, "-u", "-m", module, str(fd)]
        with subprocess.Popen(
            cmd,
            pass_fds=(fd,),
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
        ) as process:
            child.close()
            try:
                send(parent, canonical([case, str(Path(directory).resolve()), retain]))
                result = handle(parent, infer, image_shape)
                if process.wait(timeout=90) != 0:
                    raise RuntimeError("simulator shutdown failed")
                return result
            except BaseException:
                if process.poll() is None:
                    with suppress(ProcessLookupError):
                        os.killpg(process.pid, signal.SIGKILL)
                raise


def serve(fd, simulate):
    with socket.socket(fileno=fd) as stream:
        stream.set_inheritable(False)
        case, target, retain = json.loads(receive(stream))
        directory = Path(target)
        raw = directory / f"{case['work_id']}.raw" if retain else None
        simulate(
            case,
            lambda obs: actions(stream, obs),
            raw,
            directory,
            lambda result: send(stream, canonical({"result": result})),
        )
