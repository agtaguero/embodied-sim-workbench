"""Bind single native demonstrations to installed inputs. No user-provided launch commands."""

from contracts.api import CreateRun, Requirements
from contracts.api.trial import Production
from contracts.execution import Participant, RunConfig, WorkItem
from workbench.benchmarks import libero
from workbench.benchmarks.libero_tasks import LIBERO_COMMIT
from workbench.benchmarks.protocols import required_protocols

OPTIONS = {
    "libero": ("LIBERO", "在线示范", "需要已核验的 LIBERO 场景、采集脚本与转换镜像"),
    "robotwin": ("RoboTwin", "专家生成", "需要配套的 SAPIEN、规划器、机器人与场景"),
    "robocasa": ("RoboCasa365", "MimicGen 扩增", "需要匹配的生成模板与原生训练示范"),
    "robodojo": ("RoboDojo", "不可用", "上游评测版未提供原生合成入口"),
}


def catalog(site):
    enabled = {item.recipe.benchmark: item for item in site.production} if site else {}
    return [
        dict(
            id=key,
            name=name,
            operation=label,
            recipe=enabled[key].recipe if key in enabled else None,
            digest=enabled[key].digest() if key in enabled else None,
            reason=None if key in enabled else reason,
        )
        for key, (name, label, reason) in OPTIONS.items()
    ]


def validate(item):
    """Every capability represents one explicitly checked task at the site."""
    recipe = item.recipe
    config = item.request.config
    layout = config.layout
    key = recipe.benchmark
    if recipe.revision != required_protocols()[OPTIONS[key][0]]["source"]:
        raise ValueError("unverified upstream revision")
    if key == "libero" and (
        recipe.task != libero.TASK
        or recipe.revision != LIBERO_COMMIT
        or layout != libero.layout()
        or config.work[0].instruction != libero.TASK.replace("_", " ")
    ):
        raise ValueError("unexpected demonstration scene or controls")
    if key == "robotwin":
        if not any(
            case["task"] == recipe.task for case in required_protocols()["RoboTwin"]["cases"]
        ):
            raise ValueError("unknown expert")
        if layout.fps != 15 or config.work[0].initial_condition.sha256 != TWIN_CONFIG:
            raise ValueError("expected pinned demo_clean settings")
    if key == "robocasa" and (recipe.task, recipe.template) != (
        "PickPlaceCounterToSink",
        "PnPCounterToSink",
    ):
        raise ValueError("unverified source to template mapping")
    if key == "libero":
        files = {m.path: m.sha256 for m in item.inputs.files.members}
        for name, digest in CAPTURE_FILES.items():
            if files.get(name) != digest:
                raise ValueError("missing pinned capture source")
    else:
        sizes = (14, 14) if key == "robotwin" else (16, 12)
        if (
            (len(layout.state), len(layout.actions)) != sizes
            or len(layout.cameras) != 3
            or any(c.name in ("state", "actions", "task") for c in layout.cameras)
        ):
            raise ValueError("unexpected native channels")


TWIN_CONFIG = "3acfcd508078a51e3a48fd7e2f6e61c1b9a6ced0cc44dedd149b55114248e2ab"
CAPTURE_FILES = {
    "libero/scripts/collect_demonstration.py": "b0529ba1526eda5d10cc3db85c74628c95fda7a36ea420cb777bba8c44c4d311",
    "libero/scripts/init_path.py": "4cbdf2d2a452956db9d0d028211a35795c91e571a62669c8abeaf1fc0fdc038e",
}


def bind(recipe, inputs, versions, layout, instruction):
    key = recipe.benchmark
    config = RunConfig(
        schema_version="execution/1",
        task=versions["task"],
        environment=versions["environment"],
        protocol=versions["protocol"],
        participants=tuple(
            Participant(
                role=role,
                image_sha256=inputs.images[role].split("@sha256:")[1],
                launch_spec=versions[role],
            )
            for role in ("benchmark", "data")
        ),
        action_source="operator" if key == "libero" else "script",
        policy=None,
        layout=layout,
        work=(
            WorkItem(
                work_id="demo-0",
                seed=recipe.seed,
                instruction=instruction,
                initial_condition=versions["initial"],
            ),
        ),
    )
    request = CreateRun(
        config=config, requirements=Requirements(cpu_millis=6000, memory_bytes=24 * 1024**3, gpus=1)
    )
    item = Production(inputs=inputs, recipe=recipe, request=request)
    validate(item)
    return item
