"""Both roles wait for a fresh, post-allocation GPU measurement before importing engines."""

import ctypes
import json
import os
import threading
import time
from pathlib import Path

from workers.common.session import event


def memory():
    lib = ctypes.CDLL("libnvidia-ml.so.1")

    def call(name, *args):
        if getattr(lib, name)(*args) != 0:
            raise RuntimeError("NVML failed: " + name)

    call("nvmlInit_v2")
    try:
        device = ctypes.c_void_p()
        call("nvmlDeviceGetHandleByIndex_v2", 0, ctypes.byref(device))
        counters = (ctypes.c_ulonglong * 3)()
        call("nvmlDeviceGetMemoryInfo", device, ctypes.byref(counters))
        identity = ctypes.create_string_buffer(96)
        call("nvmlDeviceGetUUID", device, identity, 96)
        return identity.value.decode(), counters[1] // (1024 * 1024)
    finally:
        call("nvmlShutdown")


def admit(leader):
    path = Path("/shared/device.json")
    if leader:
        device, free = memory()
        minimum = int(os.environ["MINIMUM_MIB"])
        info = dict(device=device, free=free, minimum=minimum, admitted=free >= minimum)
        draft = path.with_suffix(".tmp")
        draft.write_text(json.dumps(info))
        draft.replace(path)
    deadline = time.monotonic() + 60
    while not path.exists():
        if time.monotonic() > deadline:
            raise TimeoutError("no device decision")
        time.sleep(0.1)
    info = json.loads(path.read_text())
    event("device", **info)
    if not info["admitted"]:
        raise SystemExit(42)
    if memory()[0] != info["device"]:
        raise RuntimeError("different GPU")

    if leader:
        threading.Thread(target=watch, daemon=True).start()


def watch():
    minimum = 1 << 30
    while True:
        try:
            free = memory()[1]
            if free < minimum:
                minimum = free
                event("low-water", free=minimum)
            if free <= 2560:
                event("memory-stop", free=free)
                os._exit(43)
        except Exception:
            os._exit(43)
        time.sleep(0.2)
