"""Development-only fault injection inside an allocated Pod. No user-selected program or host GPU."""

import os

from workbench.execution.jobs import specification

PRESSURE = """
import ctypes as c
from workers.common.device import memory
from workers.common.session import assignment,event

assignment()
cuda=c.CDLL("libcuda.so.1")
def call(name,*args):
    if getattr(cuda,name)(*args)!=0:
        raise RuntimeError(name)
call("cuInit",0)
ctx=c.c_void_p()
call("cuDevicePrimaryCtxRetain",c.byref(ctx),0)
call("cuCtxSetCurrent",ctx)
ptr=c.c_uint64()
free=memory()[1]
if not 22000<free<25000 or not 12800<=target<=15000:
    raise ValueError("outside the isolated 4090 experiment")
call("cuMemAlloc_v2",c.byref(ptr),c.c_size_t((free-target)*1024*1024))
event("pressure",start=free,target=target,measured=memory()[1])
from workers.benchmarks.libero import main
main()
"""


def inject(trial, run_id, attempt, preparation):
    job = specification(trial, run_id, attempt, preparation)
    if preparation:
        return job
    mode = os.environ["SCENARIO"]
    benchmark, policy = job["spec"]["template"]["spec"]["containers"]
    if mode in ("near", "insufficient"):
        target = trial.minimum_mib + (240 if mode == "near" else -400)
        benchmark["command"][2:] = ["-c", f"target={target}\n" + PRESSURE]
    elif mode in ("stall", "exit"):
        action = "time.sleep(120)" if mode == "stall" else "time.sleep(7); sys.exit(19)"
        policy["command"][2:] = [
            "-c",
            "import sys,time\nfrom workers.common.session import assignment\nassignment()\n"
            + action,
        ]
    else:
        raise ValueError("unknown experiment")
    return job


if __name__ == "__main__":
    from apps.orchestrator.trial import main

    main(inject)
