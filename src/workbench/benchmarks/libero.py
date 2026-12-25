"""A fixed upstream-example trial. No simulator imports or caller-supplied launch commands."""

from contracts import Version
from contracts.api import CreateRun, Requirements
from contracts.execution import (
    Camera,
    Channel,
    Layout,
    Participant,
    Policy,
    RunConfig,
    WorkItem,
)

TASK = "pick_up_the_black_bowl_between_the_plate_and_the_ramekin_and_place_it_on_the_plate"
SUITE = "libero_spatial"
WORK = ("episode-0", "episode-1")


def layout():
    def channel(name, unit, frame, mode, meaning):
        return Channel(name=name, unit=unit, frame=frame, mode=mode, meaning=meaning)

    state = [
        channel(f"eef.{axis}", "m", "world", "absolute", "end effector position") for axis in "xyz"
    ]
    state.extend(
        channel(f"eef.r{axis}", "rad", "world", "absolute", "axis angle") for axis in "xyz"
    )
    state.extend(
        channel(f"finger.{side}", "m", "gripper", "absolute", "finger joint")
        for side in ("left", "right")
    )
    actions = [
        channel(f"eef.d{axis}", "normalized", "world", "delta", "OSC position increment")
        for axis in "xyz"
    ]
    actions.extend(
        channel(f"eef.dr{axis}", "normalized", "world", "delta", "OSC rotation increment")
        for axis in "xyz"
    )
    actions.append(
        channel(
            "gripper",
            "command",
            "gripper",
            "command",
            "positive closes, negative opens, zero holds",
        )
    )
    return Layout(
        robot="panda",
        fps=20,
        state=tuple(state),
        actions=tuple(actions),
        cameras=tuple(
            Camera(name=name, height=256, width=256) for name in ("image", "wrist_image")
        ),
    )


def plan(
    versions: dict[str, Version], images: dict[str, str], retain: bool, *, resumable=False
) -> CreateRun:
    participants = tuple(
        Participant(
            role=role, image_sha256=images[role].split("@sha256:")[1], launch_spec=versions[role]
        )
        for role in ("benchmark", "policy")
    )
    policy = Policy(
        weights=versions["weights"],
        normalization=versions["normalization"],
        entry="pi05_libero",
        precision="bfloat16",
        memory="JAX 0.5.3 BFC 40%",
        compilation="--xla_gpu_autotune_level=0",
        preprocessing="RGB rotate 180 then resize_with_pad 224",
        sampling="PCG64(seed, episode, step) float32 normal 10x32, replan every 5 controls"
        if resumable
        else "OpenPI default RNG, replan every 5 controls",
        action_mapping="LIBERO OSC_POSE and PandaGripper",
        horizon=10,
    )
    work = tuple(
        WorkItem(
            work_id=name,
            seed=7,
            instruction=TASK.replace("_", " "),
            initial_condition=versions["initial"],
        )
        for name in WORK
    )
    config = RunConfig(
        schema_version="execution/1",
        task=versions["task"],
        environment=versions["environment"],
        protocol=versions["selected" if retain else "default"],
        participants=participants,
        layout=layout(),
        action_source="policy",
        policy=policy,
        work=work,
    )
    return CreateRun(
        config=config, requirements=Requirements(cpu_millis=7000, memory_bytes=40 * 1024**3, gpus=1)
    )
