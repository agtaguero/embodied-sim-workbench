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
    send(stream, canonical({"prompt": obs["prompt"]}))
    for key in ("state", *CAMERAS):
        send(stream, obs[key].tobytes())
    return np.frombuffer(receive(stream), dtype="<f8").reshape(50, 14)


def handle(stream, infer, image_shape):
    while True:
        message = json.loads(receive(stream))
        if "result" in message:
            return message["result"]
        obs = {
            "prompt": message["prompt"],
            "state": np.frombuffer(receive(stream), "<f4").reshape(14),
        }
        for camera in CAMERAS:
            obs[camera] = np.frombuffer(receive(stream), np.uint8).reshape(image_shape)
        chunk = infer(obs)
        if (
            chunk.shape != (50, 14)
            or chunk.dtype.kind != "f"
            or not np.isfinite(chunk).all()
        ):
            raise ValueError("invalid dual-arm joint actions")
        send(stream, chunk.astype("<f8", copy=False).tobytes())


def run_child(module, case, infer, directory, retain, image_shape, cwd):
    """Pass fixed-size, pickle-free arrays. Only return after the simulator exits cleanly."""
    parent, child = socket.socketpair()
    with parent, child:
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
