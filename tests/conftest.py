from pathlib import Path

import pytest

from contracts.execution import Assignment

FIXTURES = Path(__file__).parent / "fixtures"


@pytest.fixture(scope="session")
def task():
    return Assignment.model_validate_json((FIXTURES / "task.json").read_bytes())


@pytest.fixture
def staged_evaluation(tmp_path, monkeypatch):
    """Synthetic files exercise installation without staging a real scene or model."""
    from hashlib import sha256

    from contracts.api import Manifest
    from tools.evaluation import Installation, inventory, stage
    from workbench.benchmarks import evaluation

    monkeypatch.setattr(evaluation, "TOKENIZER", sha256(b"tiny").hexdigest())
    original = tmp_path / "prepared"
    config = tmp_path / "configuration"
    config.mkdir()
    records = {}

    def install(site, key="libero", seed=7, name="candidate", *, omit=None):
        base = original / name
        provider = base / key
        provider.mkdir(parents=True)
        (provider / "tiny.xml").write_bytes(b"scene")
        if key == "libero":
            for scenario in evaluation.programs(key)[0].scenarios:
                for kind, suffix in (("init_files", "pruned_init"), ("bddl_files", "bddl")):
                    path = (
                        provider
                        / "libero/libero"
                        / kind
                        / scenario.group
                        / f"{scenario.task}.{suffix}"
                    )
                    if path.name == omit:
                        continue
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(b"fixture")
        elif key == "robodojo":
            prefix = "Assets/Eval_Layout/RoboDojo/arx_x5"
            for i in range(3):
                folder = provider / prefix / str(i)
                folder.mkdir(parents=True)
                for layout in ("align_blocks_0", "align_blocks_1", "stack_blocks_0"):
                    (folder / f"{layout}.json").write_text(f'["{layout}", {i}]')
            tree = Manifest(
                members=tuple(
                    m for m in inventory(provider).members if m.path.startswith(prefix + "/")
                )
            )
            monkeypatch.setattr(evaluation, "ROBODOJO_LAYOUT_TREE", tree.digest())
            if omit:
                (provider / prefix / omit).unlink()
        elif key in ("robotwin", "robocasa"):
            names = (
                ("assets/embodiments/aloha-agilex/config.yml", "assets/objects/scene.glb")
                if key == "robotwin"
                else ("objects/kitchen/model.xml",)
            )
            for name_in_scene in names:
                if name_in_scene != omit:
                    path = provider / name_in_scene
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.write_bytes(b"fixture")
        weights = base / "input" / key
        sub, asset_id = {
            "libero": (".", "physical-intelligence/libero"),
            "robotwin": ("RoboTwin-lerobot_v30-aloha_agilex-joint-0/29999", "RoboTwin_lerobot_v30"),
            "robocasa": (".", "."),
            "robodojo": (f"seed-{seed}/59999", "arx_x5_sim"),
        }[key]
        checkpoint = weights / sub
        assets = checkpoint / "assets" / asset_id
        assets.mkdir(parents=True)
        (assets / "norm_stats.json").write_text("{}")
        (checkpoint / "params").mkdir()
        (checkpoint / "params" / "shard").write_text(name)
        tokenizer = base / "input/tokenizer"
        tokenizer.mkdir()
        (tokenizer / "paligemma_tokenizer.model").write_bytes(b"tiny")
        item = Installation(
            benchmark=key,
            directory=name,
            seed=seed,
            environment=inventory(provider).digest(),
            weights=inventory(weights.parent if key == "libero" else weights).digest(),
            minimum_mib=evaluation.ADAPTER[key][3],
            simulation=site.inputs.images["benchmark"],
        )
        return stage(site, records, original, config, item)

    return install, records, original


@pytest.fixture
def staged_demonstration(staged_evaluation, tmp_path, monkeypatch):
    import json
    from hashlib import sha256

    from contracts.api.production import Recipe, TrainingParent
    from tools.evaluation import Demonstration, inventory, stage_production
    from workbench.benchmarks import evaluation, libero, production
    from workbench.benchmarks.protocols import required_protocols

    _, catalog, root = staged_evaluation
    config = tmp_path / "configuration"

    def setup(site, key="robocasa"):
        directory = "sample-" + key
        base = root / directory
        folder = base / key
        folder.mkdir(parents=True)
        provider = production.OPTIONS[key][0]
        task = dict(
            libero=libero.TASK, robotwin="beat_block_hammer", robocasa="PickPlaceCounterToSink"
        )[key]
        recipe = Recipe(
            schema_version="production/1",
            benchmark=key,
            revision=required_protocols()[provider]["source"],
            task=task,
            seed=0,
            limit=100,
            split="train",
            recording_seconds=120 if key == "libero" else None,
            parent="train-1" if key == "robocasa" else None,
            template="PnPCounterToSink" if key == "robocasa" else None,
        )
        instruction = task.replace("_", " ")
        layout = libero.layout() if key == "libero" else evaluation.layout(key)
        if key == "libero":
            for path in (
                f"bddl_files/{libero.SUITE}/{task}.bddl",
                f"init_files/{libero.SUITE}/{task}.pruned_init",
            ):
                target = folder / "libero/libero" / path
                target.parent.mkdir(parents=True)
                target.write_bytes(b"fixture")
            for path in production.CAPTURE_FILES:
                (base / path).parent.mkdir(exist_ok=True)
                (base / path).write_bytes(b"capture")
                monkeypatch.setitem(production.CAPTURE_FILES, path, sha256(b"capture").hexdigest())
        else:
            if key == "robotwin":
                layout = layout.model_copy(update={"fps": 15})
                (folder / "demo_clean.yml").write_bytes(b"clean")
                monkeypatch.setattr(production, "TWIN_CONFIG", sha256(b"clean").hexdigest())
            else:
                (folder / "source.hdf5").write_bytes(b"human")
                parent = TrainingParent(
                    task=task,
                    trajectory_id=recipe.parent,
                    split=recipe.split,
                    sha256=sha256(b"human").hexdigest(),
                )
                (folder / "parent.json").write_bytes(parent.canonical_bytes())
            (folder / "task.json").write_text(
                json.dumps(
                    dict(
                        task=task,
                        revision=recipe.revision,
                        instruction=instruction,
                        layout_sha256=layout.digest(),
                    )
                )
            )
            scene = folder / ("assets" if key == "robotwin" else "objects")
            scene.mkdir()
            (scene / "scene.xml").write_bytes(b"asset")
        item = Demonstration(
            directory=directory,
            recipe=recipe,
            layout=layout,
            instruction=instruction,
            simulation=site.inputs.images["benchmark"],
            environment=inventory(base).digest(),
        )

        def install(plan=item):
            return stage_production(site, catalog, root, config, plan)

        return item, install

    return setup
