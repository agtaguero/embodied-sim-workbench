"""Closed set of single-node trial Jobs. Site and immutable inputs come from bootstrap."""

from dataclasses import dataclass

from contracts.api.trial import Trial

ROLES = {"benchmark": "workers.benchmarks.libero", "policy": "workers.policies.pi05"}
PYTHON = "/opt/python/bin/python3"


def specification(
    trial: Trial,
    run_id,
    attempt,
    preparation,
    *,
    data=False,
    dataset=False,
    start=None,
    production=None,
    evaluation=None,
    vectorized=False,
):
    if dataset and not data:
        raise ValueError("expected CPU dataset job")
    if data and preparation:
        raise ValueError("CPU execution is not input preparation")
    if production and (data or production not in trial.production or start not in (None, 0)):
        raise ValueError("unexpected native recipe or cursor")
    if evaluation and (data or production or evaluation not in trial.evaluations):
        raise ValueError("unexpected evaluation profile")
    if vectorized and (not evaluation or start not in (None, 0)):
        raise ValueError("invalid vectorized run or cursor")
    inputs = (production or evaluation or trial).inputs
    name = ("prepare-" if preparation else "trial-") + attempt
    labels = {"workbench-attempt": attempt}
    volumes = [
        {
            "name": "identity",
            "projected": {
                "sources": [
                    {
                        "serviceAccountToken": {
                            "path": "token",
                            "audience": "workbench",
                            "expirationSeconds": 600,
                        }
                    }
                ]
            },
        }
    ]
    pod = dict(
        automountServiceAccountToken=False,
        restartPolicy="Never",
        terminationGracePeriodSeconds=6,
        serviceAccountName="prepare" if preparation else inputs.account,
        nodeSelector={"kubernetes.io/hostname": inputs.node},
        volumes=volumes,
        containers=[],
    )
    security = {"allowPrivilegeEscalation": False, "capabilities": {"drop": ["ALL"]}}

    def volume(key, path):
        volumes.append(
            {"name": key, "hostPath": {"type": "Directory", "path": trial.root + "/" + path}}
        )

    def mount(key, path=None, write=False):
        return {
            "name": key,
            "mountPath": path or "/" + key,
            **({} if write else {"readOnly": True}),
        }

    volume("trust", "trust")
    base = [mount(k) for k in ("identity", "trust")]
    if not trial.packaged:
        volume("code", "runtime/" + inputs.code)
        base.append(mount("code"))

    def container(role, cmd, env, mounts, cpu, ram):
        values = {
            "RUN_ID": run_id,
            "CONTROL": trial.control_url,
            "PYTHONDONTWRITEBYTECODE": "1",
            "HOME": "/tmp",
            "XDG_CACHE_HOME": "/tmp/cache",
            "GIT_PYTHON_REFRESH": "quiet",
            **({"WORK_INDEX": str(start)} if start is not None else {}),
            **env,
        }
        variables = [dict(name=k, value=v) for k, v in values.items()]
        variables.append(
            dict(name="POD_UID", valueFrom={"fieldRef": {"fieldPath": "metadata.uid"}})
        )
        if role == "benchmark" and evaluation and evaluation.program.benchmark == "robodojo":
            # Only the site's operator may supply this. No fallback in an image or job.
            key = "OMNI_KIT_ACCEPT_EULA"
            variables.append(
                dict(
                    name=key,
                    valueFrom={
                        "configMapKeyRef": {
                            "name": "workbench-isaac-sim-5-1",
                            "key": key,
                            "optional": False,
                        }
                    },
                )
            )
        limits = {"cpu": str(cpu), "memory": f"{ram}Gi"}
        resources = {"requests": limits, "limits": limits}
        if not preparation and not data and role != "data":
            resources["claims"] = [{"name": "gpu"}]
        pod["containers"].append(
            dict(
                name=role,
                image=inputs.images[role],
                command=cmd,
                imagePullPolicy="IfNotPresent" if preparation or data else "Never",
                securityContext=security,
                volumeMounts=base + mounts,
                resources=resources,
                env=variables,
            )
        )

    if preparation:
        volume("original", "original")
        volume("cache", "ready")
        pod["initContainers"] = [
            dict(
                name="fetch-" + role,
                image=inputs.images[role],
                imagePullPolicy="IfNotPresent",
                securityContext=security,
                command=[
                    PYTHON,
                    "-I",
                    "-c",
                    "import glob,sys; sys.exit(bool(glob.glob('/dev/nvidia[0-9]*')))",
                ],
            )
            for role in (("benchmark",) if production else ROLES)
        ]
        container(
            "data",
            ["python", "-u", "-m", "workers.data.prepare"],
            {"PYTHONPATH": "/code", "BUNDLE_KEY": inputs.digest()},
            [mount("original"), mount("cache", write=True)],
            2,
            4,
        )
    elif data:
        volume("out", "output")
        container(
            "data",
            [
                "python",
                "-u",
                "-m",
                "workers.data.datasets" if dataset else "workers.data.inspect_file",
            ],
            {"PYTHONPATH": "/code:/opt/lerobot" if dataset else "/code"},
            [dict(mount("out", write=True), subPathExpr="$(POD_UID)")],
            2 if dataset else 1,
            8 if dataset else 1,
        )
    else:
        pod["resourceClaims"] = [dict(name="gpu", resourceClaimTemplateName="one-gpu")]
        volumes.append({"name": "shared", "emptyDir": {"sizeLimit": "1Mi"}})
        volume("out", "output")
        base.extend(
            [mount("shared", write=True), dict(mount("out", write=True), subPathExpr="$(POD_UID)")]
        )
        key = "ready/" + inputs.digest()
        volume("verified", key)
        base.append(dict(mount("verified", "/bundle-key"), subPath="ready"))
        provider = production.recipe.benchmark if production else "libero"
        if evaluation:
            provider = evaluation.program.benchmark
        volume("benchmark", key + "/" + provider)
        if not production:
            volume("policy", key + "/input")
        common = {
            "MINIMUM_MIB": str(
                evaluation.required_mib(vectorized) if evaluation else trial.minimum_mib
            ),
            "BUNDLE_KEY": inputs.digest(),
            "TOKENIZERS_PARALLELISM": "false",
        }
        modules = (
            {"benchmark": "workers.benchmarks.produce", "data": "workers.data.production"}
            if production
            else ROLES
        )
        if evaluation:
            modules = {
                "benchmark": "workers.benchmarks.evaluate",
                "policy": "workers.policies.evaluate",
            }
        for role, module in modules.items():
            path = "/code:/app:/app/packages/openpi-client/src:"
            if role == "data":
                container(
                    role,
                    ["python", "-u", "-m", module],
                    {"PYTHONPATH": "/code:/opt/lerobot", "ROLE": role, **common},
                    [],
                    2,
                    8,
                )
                continue
            if role == "policy":
                env = dict(
                    PYTHONPATH=path + "/app/src",
                    XLA_PYTHON_CLIENT_MEM_FRACTION=evaluation.memory_fraction()
                    if evaluation
                    else "0.4",
                    XLA_PYTHON_CLIENT_PREALLOCATE="true",
                    XLA_FLAGS="--xla_gpu_autotune_level=0",
                )
                target = "/inputs"
                cpu, ram = 5, 32
            else:
                target = "/app/third_party/libero" if provider == "libero" else "/materials"
                env = dict(PYTHONPATH=path + target)
                cpu, ram = (4, 16) if production else (2, 8)
            if evaluation or production:
                env.update(
                    OPENPI_DATA_HOME="/tmp/openpi",
                    NUMBA_CACHE_DIR="/tmp/numba",
                    OMP_NUM_THREADS="1",
                    MKL_NUM_THREADS="1",
                    OPENBLAS_NUM_THREADS="1",
                    HF_HUB_OFFLINE="1",
                    TRANSFORMERS_OFFLINE="1",
                    TMPDIR="/tmp",
                )
                if role == "benchmark":
                    if evaluation:
                        cpu, ram = 9, evaluation.simulator_gib(vectorized)
                    if provider == "robotwin":
                        env.update(
                            PYTHONPATH="/code:/app/robotwin:/app:/opt/deps",
                            NVIDIA_DRIVER_CAPABILITIES="all",
                            VK_ICD_FILENAMES="/code/workers/benchmarks/nvidia_icd.json",
                            __EGL_VENDOR_LIBRARY_FILENAMES="/code/workers/benchmarks/10_nvidia.json",
                        )
                    if provider == "robocasa":
                        env.update(
                            PYTHONPATH="/code:/app:/opt/deps",
                            PYNPUT_BACKEND="dummy",
                            NVIDIA_DRIVER_CAPABILITIES="compute,utility,graphics",
                            MUJOCO_GL="egl",
                            PYOPENGL_PLATFORM="egl",
                        )
                    if provider == "robodojo":
                        root = "/app/robodojo"
                        source = root + "/third_party/IsaacLab/source/"
                        env.update(
                            PYTHONPATH=":".join(
                                [
                                    "/code",
                                    root,
                                    root + "/XPolicyLab",
                                    "/opt/deps",
                                    root + "/third_party/curobo",
                                    *(
                                        source + p
                                        for p in (
                                            "isaaclab",
                                            "isaaclab_assets",
                                            "isaaclab_tasks",
                                            "isaaclab_rl",
                                        )
                                    ),
                                ]
                            )
                        )

            container(
                role,
                [PYTHON, "-u", "-m", module],
                {**common, **env, "ROLE": role},
                [mount(role, target)],
                cpu,
                ram,
            )
    return dict(
        apiVersion="batch/v1",
        kind="Job",
        metadata=dict(namespace=inputs.namespace, name=name, labels=labels),
        spec=dict(backoffLimit=0, template=dict(metadata={"labels": labels}, spec=pod)),
    )


@dataclass
class Startup:
    """First observations on a monotonic clock. Queueing never consumes the startup budget."""

    cpu: bool
    timeout: float
    scheduled: float | None = None
    allocated: float | None = None
    ready: float | None = None
    work_id: str | None = None
    progressed: float | None = None

    @classmethod
    def for_dispatch(cls, device, profile, timeout=None):
        # Cold Kit shader compilation precedes the first camera observation.
        # A preparation Job for the same profile never loads Kit.
        if timeout is None:
            kit = device and profile is not None and profile.program.benchmark == "robodojo"
            timeout = 480 if kit else 90
        return cls(not device, timeout)

    def stalled(self, now, work_id):
        """Reset the execution deadline only on a durable move to another batch."""
        if self.ready is None:
            return False
        if self.progressed is None:
            self.work_id = work_id
            self.progressed = self.ready
        elif work_id != self.work_id:
            self.work_id = work_id
            self.progressed = now
        return now - self.progressed > 600

    @property
    def start(self):
        if self.cpu or self.scheduled is None:
            return self.scheduled
        return max(self.scheduled, self.allocated) if self.allocated is not None else None

    def observe(self, now, scheduled, allocated, ready):
        if scheduled and self.scheduled is None:
            self.scheduled = now
        if allocated and self.allocated is None:
            self.allocated = now
        if self.start is None:
            return "waiting"
        if self.ready is None:
            if now - self.start >= self.timeout:
                return "startup-timeout"
            if ready:
                self.ready = now
        return "running" if self.ready is not None else "starting"
