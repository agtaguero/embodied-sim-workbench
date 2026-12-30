"""Pinned protocol catalogue and server-side selection. Never accept executable launch fields."""

from collections import defaultdict
from functools import lru_cache
from statistics import fmean, pstdev

from contracts.api import Manifest
from contracts.api.evaluation import DEFAULT_MEMORY, ROBODOJO_MEMORY, Program
from contracts.execution import Camera, Channel, Layout, Policy, Scenario
from workbench.benchmarks import libero
from workbench.benchmarks.production import OPTIONS
from workbench.benchmarks.protocols import required_protocols

TOKENIZER = "8986bb4f423f07f8c7f70d0dbe3526fb2316056c17bae71b1ea975e77a168fc6"
# The standalone simulation role checks the same 8,070 layouts without importing control.
ROBODOJO_LAYOUT_ROOT = "Assets/Eval_Layout/RoboDojo/arx_x5/"
ROBODOJO_LAYOUT_TREE = "f5c3325152256b986d8484b940e112e8e860e418adc054abf6cbf8d73c8f3d55"
# Adapter version here describes the wire and control conventions. Actual role images are
# independent versioned launch dependencies and are included in the comparison key.
ADAPTER = {
    "libero": ("pi05_libero", "libero-independent-v1", 5, 13660),
    "robotwin": ("pi05_aloha_agilex_joint", "robotwin-joint-v1", 50, 18000),
    "robocasa": ("pi05_pretrain_human300", "robocasa-pretrain-v1", 5, 18000),
    "robodojo": ("pi05_arx_x5_joint", "robodojo-joint-v1", 50, 22500),
}


@lru_cache(maxsize=4)
def programs(key):
    protocol = required_protocols()[OPTIONS[key][0]]
    groups = defaultdict(list)
    for case in protocol["cases"]:
        fields = dict(case)
        weights = fields.pop("weights")
        groups[weights].append(Scenario(**fields))
    return tuple(
        Program(
            benchmark=key,
            revision=protocol["source"],
            adapter=ADAPTER[key][1],
            reference_weights=weights,
            scenarios=tuple(scenarios),
        )
        for weights, scenarios in groups.items()
    )


def layout(key):
    if key == "libero":
        base = libero.layout()
        return base.model_copy(
            update={
                "cameras": tuple(Camera(name=c.name, height=128, width=128) for c in base.cameras)
            }
        )

    def component(name, unit, frame, mode="absolute"):
        return Channel(name=name, unit=unit, frame=frame, mode=mode, meaning=name.replace(".", " "))

    if key == "robocasa":
        state = tuple(
            component(f"{name}.{axis}", unit, frame)
            for name, axes, unit, frame in (
                ("eef.pos", "xyz", "m", "base"),
                ("eef.quat", "xyzw", "unit", "base"),
                ("base.pos", "xyz", "m", "world"),
                ("base.quat", "xyzw", "unit", "world"),
                ("fingers", "lr", "m", "gripper"),
            )
            for axis in axes
        )

        # Gym receives unthresholded model commands. These are not achieved
        # positions or velocities, and may exceed the controller input interval.
        def command(name, frame, mode, meaning):
            return Channel(
                name=name, unit="normalized command", frame=frame, mode=mode, meaning=meaning
            )

        actions = (
            *(
                command(
                    "eef.d" + axis, "base", "delta", f"OSC {axis} translation, scaled to ±0.05 m"
                )
                for axis in "xyz"
            ),
            *(
                command(
                    "eef.dr" + axis, "base", "delta", f"OSC {axis} axis-angle, scaled to ±0.5 rad"
                )
                for axis in "xyz"
            ),
            command("gripper", "gripper", "command", "Open below 0.5, close otherwise"),
            command("base.dx", "base heading", "velocity", "Forward velocity command"),
            command("base.dy", "base heading", "velocity", "Lateral velocity command"),
            command("base.yaw", "base heading", "velocity", "Angular velocity command about z"),
            command("base.torso", "base", "delta", "Torso height increment along z"),
            command(
                "base.mode", "base", "command", "Base control mode, -1 below 0.5 and +1 otherwise"
            ),
        )
        cameras = tuple(
            Camera(name=c, height=256, width=256)
            for c in ("robot0_agentview_left", "robot0_agentview_right", "robot0_eye_in_hand")
        )
        return Layout(robot="PandaOmron", fps=20, state=state, actions=actions, cameras=cameras)
    if key not in ("robotwin", "robodojo"):
        raise ValueError("unsupported benchmark")
    dual = tuple(
        component(f"{side}.{name}", "fraction" if name == "gripper" else "rad", side)
        for side in ("left", "right")
        for name in ("j0", "j1", "j2", "j3", "j4", "j5", "gripper")
    )
    twin = key == "robotwin"
    return Layout(
        robot="aloha_agilex" if twin else "arx_x5",
        fps=10 if twin else 25,
        state=dual,
        actions=dual,
        cameras=tuple(
            Camera(name=c, height=240 if twin else 480, width=320 if twin else 640)
            for c in ("cam_high", "cam_left_wrist", "cam_right_wrist")
        ),
    )


def policy(key, weights, normalization):
    entry, _, replan, _ = ADAPTER[key]
    horizon = 10 if key == "libero" else 50
    preprocessing, action_mapping = {
        "libero": ("RGB rotate 180 then pad 224, quantiles", "LIBERO OSC_POSE and PandaGripper"),
        "robotwin": (
            "ALOHA AgileX 3 RGB, joint state, quantiles",
            "dual 6+1 absolute joint targets",
        ),
        "robocasa": (
            "3 RGB, state padded to 32, mean and std",
            "12 native end effector, gripper and base controls",
        ),
        "robodojo": ("ARX X5 3 RGB, joint state, quantiles", "dual 6+1 absolute joint targets"),
    }[key]
    return Policy(
        weights=weights,
        normalization=normalization,
        entry=entry,
        precision="bfloat16",
        memory=ROBODOJO_MEMORY if key == "robodojo" else DEFAULT_MEMORY,
        compilation="--xla_gpu_autotune_level=0",
        preprocessing=preprocessing,
        sampling=f"PCG64(seed, episode, step) float32 normal {horizon}x32, replan every {replan} controls",
        action_mapping=action_mapping,
        horizon=horizon,
    )


def checkpoint(key, files, *, seed=None):
    """Weight manifests have names relative to a benchmark root, except the legacy LIBERO bundle."""
    if key == "robodojo" and seed not in (0, 1, 2):
        raise ValueError("unknown RoboDojo checkpoint seed")
    prefix = "input/" if key == "libero" else "input/" + key + "/"
    # Match the restore and normalization paths used by each pinned policy.
    # Fine-tuned checkpoints can have different shard names, counts and hashes.
    root, assets = {
        "libero": ("libero/", "physical-intelligence/libero/"),
        "robotwin": ("RoboTwin-lerobot_v30-aloha_agilex-joint-0/29999/", "RoboTwin_lerobot_v30/"),
        "robocasa": ("", ""),
        "robodojo": (f"seed-{seed}/59999/", "arx_x5_sim/"),
    }[key]
    paths = {m.path: m for m in files if m.path.startswith("input/")}
    tokenizer = paths.get("input/tokenizer/paligemma_tokenizer.model")
    if (
        not tokenizer
        or not tokenizer.size
        or tokenizer.sha256 != TOKENIZER
        or any(m != tokenizer and not m.path.startswith(prefix + root) for m in paths.values())
    ):
        raise ValueError("unexpected policy input")
    members = tuple(
        m.model_copy(update={"path": m.path.removeprefix(prefix)})
        for m in paths.values()
        if m.path.startswith(prefix)
    )
    norms = [m for m in members if m.path.rsplit("/", 1)[-1] == "norm_stats.json"]
    if (
        len(norms) != 1
        or norms[0].path != root + "assets/" + assets + "norm_stats.json"
        or not norms[0].size
        or prefix + root + "params" in paths
        or not any(m.size and m.path.startswith(root + "params/") for m in members)
    ):
        raise ValueError("expected one complete model and its normalization")
    return Manifest(members=members), norms[0]


def validate(profile):
    key = profile.program.benchmark
    spec = profile.policy
    bundle = profile.inputs
    if (
        profile.program not in programs(key)
        or profile.minimum_mib < ADAPTER[key][3]
        or profile.layout != layout(key)
        or spec != policy(key, spec.weights, spec.normalization)
    ):
        raise ValueError("unexpected evaluation protocol, policy or controls")
    weights, normalization = checkpoint(
        key, bundle.files.members, seed=profile.program.scenarios[0].seed
    )
    if spec.weights.sha256 != weights.digest() or spec.normalization.sha256 != normalization.sha256:
        raise ValueError("wrong checkpoint or normalization")
    data = tuple(m for m in bundle.files.members if not m.path.startswith("input/"))
    if bundle.inventory:
        if data != (bundle.inventory.index,) or data[0].path != key + "/wb-inventory.json":
            raise ValueError("different scene inventory")
    else:
        env = Manifest(
            members=tuple(
                m.model_copy(update={"path": m.path.removeprefix(key + "/")})
                for m in data
                if m.path.startswith(key + "/")
            )
        )
        if (
            len(env.members) != len(data)
            or not data
            or env.version("environment").sha256 != profile.environment.sha256
        ):
            raise ValueError("invalid scene binding")
        validate_scenes(profile.program, env)


def validate_scenes(program, environment):
    """Check the pinned layout tree or required scene files before offering a suite."""
    key = program.benchmark
    if key == "robodojo":
        layouts = Manifest(
            members=tuple(m for m in environment.members if m.path.startswith(ROBODOJO_LAYOUT_ROOT))
        )
        if layouts.digest() != ROBODOJO_LAYOUT_TREE:
            raise ValueError("wrong revision or incomplete RoboDojo layouts")
        return
    paths = {m.path for m in environment.members if m.size}
    if key == "robotwin":
        if "assets/embodiments/aloha-agilex/config.yml" not in paths or not any(
            p.startswith("assets/objects/") for p in paths
        ):
            raise ValueError("incomplete RoboTwin scenes or ALOHA configuration")
        return
    if key == "robocasa":
        if not any(p.startswith("objects/") and p.endswith(".xml") for p in paths):
            raise ValueError("incomplete RoboCasa365 scenes")
        return
    for s in program.scenarios:
        if (
            f"libero/libero/init_files/{s.group}/{s.task}.pruned_init" not in paths
            or f"libero/libero/bddl_files/{s.group}/{s.task}.bddl" not in paths
        ):
            raise ValueError("incomplete LIBERO scenes")


def catalog(site):
    installed = site.evaluations if site else ()
    output = []
    for key, (label, *_) in OPTIONS.items():
        choices = []
        for p in programs(key):
            profiles = [
                dict(
                    digest=profile.digest(),
                    weights=profile.policy.weights,
                    reference=profile.policy.weights.sha256 == p.reference_weights,
                    minimum_mib=profile.required_mib(),
                    vectorized_mib=profile.required_mib(True) if key == "libero" else None,
                    environment=profile.environment,
                )
                for profile in installed
                if profile.program == p
            ]
            choices.append(dict(program=p, digest=p.digest(), profiles=profiles))
        protocol = required_protocols()[label]
        output.append(
            dict(
                id=key,
                name=label,
                programs=choices,
                episodes=protocol["episodes"],
                initialization=protocol["initialization"],
                metric=protocol["metric"],
                policy=protocol["policy"],
                reason=None
                if all(c["profiles"] for c in choices)
                else "需要安装并核验对应种子的 Isaac Sim、布局和 ARX X5 权重"
                if key == "robodojo"
                else "本站尚未核验对应场景、模型与执行镜像",
            )
        )
    return dict(binding=site.digest() if site else None, benchmarks=output)


def resolve(site, selection):
    if selection.binding != site.digest():
        raise ValueError("evaluation installation changed")
    installed = {
        p.digest(): p for p in site.evaluations if p.program.benchmark == selection.benchmark
    }
    if any(d not in installed for d in selection.profiles):
        raise ValueError("profile not installed")
    used = set()
    plans = []
    for choice in selection.cases:
        matched = False
        for d in selection.profiles:
            p = installed[d]
            if any(choice.accepts(c) for c in p.program.scenarios):
                matched = True
                used.add(d)
                plans.append(p.request(choice))
        if not matched:
            raise ValueError("task, seed or count outside selected profiles")
    if len(used) != len(selection.profiles) or selection.interactive and len(plans) != 1:
        raise ValueError("unmatched model or invalid priority")
    return plans


def native(rows):
    """Score complete task/seed cells separately from observed episode means."""
    if not rows:
        return []
    key = rows[0]["benchmark"]
    required = defaultdict(list)
    conditions = {}
    for program in programs(key):
        protocol = program.digest()
        for case in program.scenarios:
            task = case.task
            if key == "robodojo" and case.group == "Generalization":
                task = task.removesuffix("_random")
            condition = case.group, case.task, case.seed
            required[case.group, task, case.seed].append((condition, case.repetitions))
            conditions[condition] = (protocol, case.repetitions, program.reference_weights)

    models = defaultdict(dict)
    for row in rows:
        condition = row["group"], row["task"], row["seed"]
        known = conditions.get(condition)
        if not known or (row["protocol"], row["maximum"]) != known[:2]:
            # Keep historical observations readable without imposing a newer protocol.
            return []
        weights = row["weights"].sha256
        # Only the pinned per-seed mapping establishes that distinct checkpoints
        # form one RoboDojo policy. Other models must stay separate.
        model = None if weights == known[2] else weights
        if condition in models[model]:
            raise ValueError("duplicate native task result")
        models[model][condition] = row

    tables = []
    for model, results in models.items():
        cells = []
        for (group, task, seed), parts in required.items():
            observed = [results[k] for k, _ in parts if k in results]
            count = sum(n for _, n in parts)
            valid = sum(r["valid"] for r in observed)
            # A complete Generalization cell needs both the base and random 25,
            # even when only one variant was selected by the user.
            complete = all(k in results and results[k]["valid"] == n for k, n in parts)
            cells.append(
                dict(
                    group=group,
                    task=task,
                    seed=seed,
                    required=count,
                    valid=valid,
                    success_rate=sum(r["successes"] for r in observed) / count
                    if complete
                    else None,
                    mean_score=sum(r["score_sum"] for r in observed) / count if complete else None,
                )
            )
        weights = {r["seed"]: r["weights"].sha256 for r in results.values()}
        filled = sum(c["success_rate"] is not None for c in cells)
        tables.append(
            dict(
                reference=model is None,
                weights=[dict(seed=s, sha256=h) for s, h in sorted(weights.items())],
                filled=filled,
                required=len(cells),
                complete=filled == len(cells),
                groups=dimensions(cells),
                cells=cells,
            )
        )
    return tables


def dimensions(cells):
    """Match RoboDojo's policy_seed_summary: per-seed task means, then mean and population SD."""
    output = []
    for name in dict.fromkeys(c["group"] for c in cells):
        selected = [c for c in cells if c["group"] == name]
        seeds = defaultdict(list)
        for cell in selected:
            if cell["success_rate"] is not None:
                seeds[cell["seed"]].append(cell)
        group = dict(group=name, filled=sum(map(len, seeds.values())), required=len(selected))
        for metric, spread in (("success_rate", "success_std"), ("mean_score", "score_std")):
            scores = [fmean(c[metric] for c in rows) for rows in seeds.values()]
            group[metric] = fmean(scores) if scores else None
            group[spread] = pstdev(scores) if scores else None
        output.append(group)
    return output
