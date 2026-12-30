"""Trusted profiles, matrix expansion, resource checks and cursor invariants."""

import json
from itertools import permutations
from pathlib import Path

import pytest

from contracts import Version
from contracts.api import Manifest
from contracts.api.evaluation import Choice, Selection
from contracts.api.trial import Inputs, Trial
from contracts.artifacts import Measurement, Member
from tools.delivery.build import paths
from workbench.access import Conflict
from workbench.benchmarks import evaluation, libero
from workbench.execution.evaluations import comparison_key, summarize
from workbench.execution.jobs import specification
from workers.data.prepare import prepare


@pytest.fixture
def site():
    names = (
        "weights",
        "normalization",
        "task",
        "initial",
        "environment",
        "selected",
        "default",
        "policy",
        "benchmark",
        "data",
    )
    versions = {name: Version(version_id=name, sha256="0" * 64) for name in names}
    images = {
        role: "local/" + role + "@sha256:" + "1" * 64 for role in ("policy", "benchmark", "data")
    }
    return Trial(
        inputs=Inputs(
            project="test",
            node="node",
            namespace="lab",
            account="worker",
            code="c" * 64,
            images=images,
            files=Manifest(members=(Member(path="a", size=4, sha256="a" * 64),)),
        ),
        minimum_mib=13660,
        control_url="https://test",
        root="/example",
        packaged=True,
        recipe=versions["data"],
        default=libero.plan(versions, images, False),
        selected=libero.plan(versions, images, True),
    )


def matrix(site, profiles):
    site = Trial.model_validate_json(
        site.model_copy(update={"evaluations": profiles}).canonical_bytes()
    )
    body = Selection(
        benchmark=profiles[0].program.benchmark,
        binding=site.digest(),
        profiles=tuple(p.digest() for p in profiles),
        cases=tuple(
            Choice(group=c.group, task=c.task, seed=c.seed, count=c.repetitions)
            for p in profiles
            for c in p.program.scenarios
        ),
    )
    return site, body


@pytest.mark.parametrize(
    ("key", "seeds", "rows", "episodes"),
    [
        ("libero", [7], 40, 800),
        ("robocasa", [7], 50, 2500),
        ("robotwin", [0], 100, 10000),
        ("robodojo", [0, 1, 2], 162, 6300),
    ],
)
def test_locked_schedule_and_bounds(staged_evaluation, site, key, seeds, rows, episodes):
    install, _, _ = staged_evaluation
    profiles = tuple(install(site, key, seed, "input-" + str(seed)) for seed in seeds)
    candidate, body = matrix(site, profiles)
    plans = evaluation.resolve(candidate, body)
    assert len(plans) == rows and sum(len(p.config.work) for p in plans) == episodes
    assert all(p.config.evaluation.vectorized == (key == "libero") for p in plans)
    assert all(candidate.profile(p).program.benchmark == key for p in plans)
    assert candidate.default == site.default and not candidate.retained(plans[0])
    assert candidate.digest() == Trial.model_validate_json(candidate.canonical_bytes()).digest()
    installed = evaluation.catalog(candidate)["benchmarks"]
    assert [row["id"] for row in installed if not row["reason"]] == [key]
    assert all(d["reason"] for d in evaluation.catalog(None)["benchmarks"])
    with pytest.raises(ValueError):
        evaluation.resolve(site, body)
    with pytest.raises(ValueError):
        evaluation.resolve(candidate, body.model_copy(update={"profiles": ("e" * 64,)}))
    with pytest.raises(ValueError):
        evaluation.resolve(
            candidate,
            body.model_copy(
                update={"cases": (body.cases[0].model_copy(update={"task": "not-registered"}),)}
            ),
        )
    with pytest.raises(ValueError):
        candidate.profile(plans[0].model_copy(update={"sources": (site.recipe,)}))
    vectorized = plans[0].config.evaluation.vectorized
    job = specification(
        candidate, "run", "attempt", False, start=0, evaluation=profiles[0], vectorized=vectorized
    )
    pod = job["spec"]["template"]["spec"]
    requested = sum(
        int(c["resources"]["requests"]["memory"].removesuffix("Gi")) for c in pod["containers"]
    )
    required = {"libero": 24048, "robotwin": 18944, "robocasa": 18000, "robodojo": 24048}[key]
    assert profiles[0].policy.memory == (
        "JAX 0.5.3 BFC 36%" if key == "robodojo" else "JAX 0.5.3 BFC 40%"
    )
    assert profiles[0].required_mib(vectorized) == required
    stricter = profiles[0].model_copy(update={"minimum_mib": 30000})
    assert stricter.required_mib(vectorized) == 30000
    if not vectorized:
        with pytest.raises(ValueError, match="only LIBERO"):
            profiles[0].required_mib(True)
    for container in pod["containers"]:
        env = {v["name"]: v.get("value") for v in container["env"]}
        assert env["MINIMUM_MIB"] == str(required)
        if container["name"] == "policy":
            assert env["XLA_PYTHON_CLIENT_MEM_FRACTION"] == ("0.36" if key == "robodojo" else "0.4")
            assert env["XLA_PYTHON_CLIENT_PREALLOCATE"] == "true"
            assert env["XLA_FLAGS"] == "--xla_gpu_autotune_level=0"
        else:
            assert "XLA_PYTHON_CLIENT_MEM_FRACTION" not in env
    license_key = "OMNI_KIT_ACCEPT_EULA"
    for role in pod["containers"]:
        injected = [v for v in role["env"] if v["name"] == license_key]
        if role["name"] == "benchmark" and key == "robodojo":
            assert injected == [
                {
                    "name": license_key,
                    "valueFrom": {
                        "configMapKeyRef": {
                            "name": "workbench-isaac-sim-5-1",
                            "key": license_key,
                            "optional": False,
                        }
                    },
                }
            ]
        else:
            assert not injected
    preparation = specification(candidate, "run", "attempt", True, evaluation=profiles[0])
    assert all(
        v["name"] != license_key
        for c in preparation["spec"]["template"]["spec"]["containers"]
        for v in c["env"]
    )
    assert requested == (80 if vectorized else 64)
    assert plans[0].requirements.memory_bytes == requested * 1024**3
    with pytest.raises(ValueError):
        specification(
            candidate, "run", "attempt", False, start=1, evaluation=profiles[0], vectorized=True
        )
    assert len(pod["containers"]) == 2 and pod["resourceClaims"][0]["name"] == "gpu"
    for c in pod["containers"]:
        assert c["command"][-1].endswith(".evaluate") and c["resources"]["claims"] == [
            {"name": "gpu"}
        ]
        assert c["image"] == profiles[0].inputs.images[c["name"]]
        assert not any(k["name"] == "code" for k in c["volumeMounts"])
    with pytest.raises(ValueError):
        specification(site, "a", "b", False, evaluation=profiles[0])


@pytest.mark.parametrize("key", evaluation.ADAPTER)
def test_packaged_evaluation_includes_job_entrypoints(staged_evaluation, site, key):
    """Independent engine probes don't go through the dispatched module."""
    install, _, _ = staged_evaluation
    seed = evaluation.programs(key)[0].scenarios[0].seed
    profile = install(site, key, seed)
    candidate, _ = matrix(site, (profile,))
    root = Path(__file__).resolve().parents[2]
    manifests = json.loads((root / "deploy/images/roles.json").read_bytes())
    roles = {
        "data": "worker-data",
        "policy": "worker-policy-pi05",
        "benchmark": f"worker-sim-{key}",
    }
    for preparing in (True, False):
        job = specification(candidate, "run", "attempt", preparing, evaluation=profile)
        containers = job["spec"]["template"]["spec"]["containers"]
        assert {c["name"] for c in containers} == (
            {"data"} if preparing else {"benchmark", "policy"}
        )
        for container in containers:
            role = roles[container["name"]]
            command = container["command"]
            module = command[command.index("-m") + 1]
            assert module.replace(".", "/") + ".py" in set(paths(root, manifests[role])), role


def test_existing_dojo_allocation_keeps_its_identity_and_headroom(staged_evaluation, site):
    install, _, _ = staged_evaluation
    new = install(site, "robodojo", 0)
    policy = new.policy.model_copy(update={"memory": "JAX 0.5.3 BFC 40%"})
    old = new.model_copy(update={"policy": policy})
    retained, _ = matrix(site, (old,))
    assert retained.evaluations[0].digest() == old.digest() != new.digest()
    assert old.required_mib() == 24576
    job = specification(retained, "run", "attempt", False, start=0, evaluation=old)
    pod = job["spec"]["template"]["spec"]
    [worker] = [c for c in pod["containers"] if c["name"] == "policy"]
    env = {v["name"]: v.get("value") for v in worker["env"]}
    assert env["XLA_PYTHON_CLIENT_MEM_FRACTION"] == "0.4"
    assert env["MINIMUM_MIB"] == "24576"
    with pytest.raises(ValueError, match="policy"):
        evaluation.validate(old)
    unknown = new.policy.model_copy(update={"memory": "JAX 0.5.3 BFC 35%"})
    with pytest.raises(ValueError, match="allocation"):
        new.model_copy(update={"policy": unknown}).required_mib()


def test_dojo_pairs_layout_seeds_and_checkpoints_independently_of_selection_order(
    staged_evaluation, site
):
    install, _, _ = staged_evaluation
    profiles = tuple(install(site, "robodojo", seed, f"seed-{seed}") for seed in range(3))
    candidate, selection = matrix(site, profiles)
    # The catalogue and the user's selection may enumerate models in different orders.
    reordered = selection.model_copy(update={"profiles": tuple(reversed(selection.profiles))})
    plans = evaluation.resolve(candidate, reordered)
    for choice, plan in zip(selection.cases, plans, strict=True):
        assert plan.config.evaluation.scenario.seed == choice.seed
        assert plan.config.policy.weights == profiles[choice.seed].policy.weights

    for profile, other in permutations(profiles, 2):
        # Both inputs are valid separately. Swapping either side must fail before activation.
        with pytest.raises(ValueError):
            evaluation.validate(
                profile.model_copy(update={"program": other.program, "protocol": other.protocol})
            )
        with pytest.raises(ValueError):
            evaluation.validate(profile.model_copy(update={"policy": other.policy}))


def result_for_comparison(scene):
    return Measurement(
        success=False,
        score=0.0,
        instruction="Move the object",
        frame_count=600,
        observation_count=601,
        requests=120,
        seconds=2.5,
        native_seed=7,
        scene_sha256=scene,
    )


def test_comparison_needs_observed_scenes_and_prompts_and_ignores_outcome(staged_evaluation, site):
    p = staged_evaluation[0](site)
    _, body = matrix(site, (p,))
    cfg = p.request(body.cases[0].model_copy(update={"count": 2})).config
    first = result_for_comparison("1" * 64)
    second = result_for_comparison("2" * 64)
    key = comparison_key(cfg, [first, second])
    assert key
    assert comparison_key(cfg, []) is None
    old = result_for_comparison(None)
    assert comparison_key(cfg, [first, old]) is None
    assert b"scene_sha256" not in old.canonical_bytes()
    assert (
        Measurement.model_validate_json(old.canonical_bytes()).canonical_bytes()
        == old.canonical_bytes()
    )
    assert key != comparison_key(cfg, [first])
    assert key != comparison_key(cfg, [second, first])
    assert key != comparison_key(cfg, [first, first])
    different = second.model_copy(update={"instruction": "Another task"})
    assert key != comparison_key(cfg, [first, different])
    success = second.model_copy(update={"success": True, "score": 1.0, "seconds": 1.0})
    assert key == comparison_key(cfg, [first, success])


def test_vector_reports_last_finish_not_summed_slot_durations(staged_evaluation, site):
    p = staged_evaluation[0](site)
    _, body = matrix(site, (p,))
    cfg = p.request(body.cases[0]).config
    item = {"benchmark": "libero"}
    results = [result_for_comparison("2" * 64) for _ in range(20)]
    results[2] = results[2].model_copy(update={"seconds": 4.25})
    [empty] = summarize([(item, cfg, [])])["runs"]
    [full] = summarize([(item, cfg, results)])["runs"]
    assert empty["seconds"] == 0 and empty["comparison"] is None
    assert full["seconds"] == 4.25 and full["comparison"]


def test_robocasa_layout_and_prompt_alone_do_not_establish_equal_resets(staged_evaluation, site):
    p = staged_evaluation[0](site, "robocasa")
    _, body = matrix(site, (p,))
    cfg = p.request(body.cases[0].model_copy(update={"count": 2})).config
    legacy = result_for_comparison("1" * 64).model_copy(update={"native_seed": None})
    assert b"initial_state_sha256" not in legacy.canonical_bytes()
    prior = Measurement.model_validate_json(legacy.canonical_bytes())
    assert prior.digest() == legacy.digest()
    [row] = summarize([({"benchmark": "robocasa"}, cfg, [prior])])["runs"]
    assert row["valid"] == 1 and row["comparison"] is None
    left = legacy.model_copy(update={"initial_state_sha256": "2" * 64})
    right = legacy.model_copy(update={"initial_state_sha256": "3" * 64})
    key = comparison_key(cfg, [left, right])
    assert key and key != comparison_key(cfg, [right, left])
    assert comparison_key(cfg, [left, prior]) is None
    assert key == comparison_key(cfg, [left.model_copy(update={"seconds": 100.0}), right])


def test_inventory_corruption_and_model_comparison(staged_evaluation, site, tmp_path):
    install, _, folder = staged_evaluation
    p = install(site)
    other = install(site, name="fine-tuned")
    activated, body = matrix(site, (p,))
    selected = body.cases[0].model_copy(update={"count": 1, "retain": 0})
    request = p.request(selected)
    assert activated.retained(request) == ("episode-0",)
    measured = result_for_comparison("b" * 64)
    key = comparison_key(request.config, [measured])
    assert key and key == comparison_key(other.request(selected).config, [measured])
    assert key != comparison_key(p.request(body.cases[0]).config, [measured])
    assert not request.config.evaluation.vectorized
    assert request.config.layout.cameras[0].height == 128
    incoming = p.inputs
    cache = tmp_path / "cache"
    cache.mkdir()
    assert prepare(incoming, folder, cache) == "prepared"
    assert prepare(incoming, folder, cache) == "reused"
    assert incoming.required_bytes() == sum(
        f.size for f in incoming.members(incoming.origin(folder))
    )
    (cache / incoming.digest() / "libero/tiny.xml").write_text("stale")
    assert prepare(incoming, folder, cache) == "prepared"
    (incoming.origin(folder) / incoming.inventory.index.path).write_text("{}")
    with pytest.raises(ValueError):
        prepare(incoming, folder, cache)
    for changed in (
        {"minimum_mib": 1},
        {"policy": other.policy},
        {"program": p.program.model_copy(update={"revision": "0" * 40})},
    ):
        with pytest.raises(ValueError):
            evaluation.validate(p.model_copy(update=changed))


def test_reject_duplicate_or_ambiguous_plans(site, staged_evaluation):
    p = staged_evaluation[0](site)
    activated, body = matrix(site, (p,))
    chosen = body.cases[0]
    assert "evaluations" not in site.model_dump()
    assert "inventory" not in site.inputs.model_dump()
    assert "evaluation" not in site.default.config.model_dump()
    for changes in (
        {"interactive": True},
        {"cases": (chosen, chosen)},
        {"profiles": body.profiles * 2},
    ):
        with pytest.raises(ValueError):
            Selection.model_validate_json(body.model_copy(update=changes).canonical_bytes())
    with pytest.raises(ValueError):
        Choice(group=chosen.group, task=chosen.task, seed=7, count=1, retain=1)
    with pytest.raises(ValueError):
        p.request(chosen.model_copy(update={"count": 21}))
    with pytest.raises(ValueError):
        Trial.model_validate_json(
            activated.model_copy(update={"evaluations": (p, p)}).canonical_bytes()
        )


def test_single_interactive_episode_cannot_multiply_across_weights(staged_evaluation, site):
    p = staged_evaluation[0](site)
    _, request = matrix(site, (p,))
    with pytest.raises(ValueError, match="single episode"):
        Selection(
            benchmark="libero",
            binding=request.binding,
            profiles=(p.digest(), "a" * 64),
            cases=(request.cases[0].model_copy(update={"count": 1}),),
            interactive=True,
        )


@pytest.mark.parametrize(
    ("key", "seed"), [("libero", 7), ("robotwin", 0), ("robocasa", 7), ("robodojo", 2)]
)
def test_checkpoint_requires_the_loader_paths_but_allows_finetunes(
    staged_evaluation, site, key, seed
):
    profile = staged_evaluation[0](site, key, seed)
    files = profile.inputs.files.members
    model, stats = evaluation.checkpoint(key, files, seed=seed)
    assert model.digest() == profile.policy.weights.sha256 != profile.program.reference_weights
    assert stats.sha256 == profile.policy.normalization.sha256
    weight = next(m for m in files if m.path.endswith("/params/shard"))
    norm = next(m for m in files if m.path.endswith("/norm_stats.json"))
    root = weight.path.removesuffix("params/shard")
    rest = [m for m in files if m not in (weight, norm)]
    wrong_norm = norm.model_copy(update={"path": root + "assets/wrong/norm_stats.json"})
    for changed in (
        [norm],
        [weight, wrong_norm],
        [weight, norm, wrong_norm],
        [weight, norm.model_copy(update={"size": 0})],
        [weight.model_copy(update={"size": 0}), norm],
        [weight.model_copy(update={"path": root + "params"}), norm],
        [weight.model_copy(update={"path": root + "params"}), weight, norm],
        [weight.model_copy(update={"path": root + "backup/params/shard"}), norm],
    ):
        manifest = Manifest(members=tuple(sorted(rest + changed, key=lambda m: m.path)))
        invalid = profile.inputs.model_copy(update={"files": manifest})
        with pytest.raises(ValueError, match="complete model"):
            evaluation.validate(profile.model_copy(update={"inputs": invalid}))
    if key == "robodojo":
        with pytest.raises(ValueError):
            evaluation.checkpoint(key, files, seed=0)


def simulated_rows(key):
    """Synthetic arithmetic fixtures. No benchmark execution or qualification."""
    for program in evaluation.programs(key):
        protocol = program.digest()
        for c in program.scenarios:
            yield dict(
                benchmark=key,
                group=c.group,
                seed=c.seed,
                task=c.task,
                maximum=c.repetitions,
                valid=c.repetitions,
                successes=0,
                score_sum=0.0,
                protocol=protocol,
                weights=Version(version_id="fixture", sha256=program.reference_weights),
            )


@pytest.mark.parametrize(
    ("key", "counts"),
    [
        ("libero", [10, 10, 10, 10]),
        ("robotwin", [50, 50]),
        ("robocasa", [18, 16, 16]),
        ("robodojo", [36, 24, 24, 18, 24]),
    ],
)
def test_fixed_protocol_coverage_and_blank_missing_cells(key, counts):
    rows = list(simulated_rows(key))
    [full] = evaluation.native(rows)
    assert full["complete"] and full["reference"]
    assert [g["filled"] for g in full["groups"]] == counts
    assert full["filled"] == full["required"] == sum(counts)
    assert all(g["success_rate"] == g["mean_score"] == 0 for g in full["groups"])
    rows[0]["valid"] -= 1
    [partial] = evaluation.native(rows)
    assert not partial["complete"] and partial["filled"] == sum(counts) - 1
    cell = partial["cells"][0]
    assert cell["valid"] == cell["required"] - 1
    assert cell["success_rate"] is None and cell["mean_score"] is None
    assert evaluation.native([dict(rows[0], protocol="a" * 64)]) == []


def test_dojo_pairs_variants_and_weights_seeds_equally_after_averaging_complete_tasks():
    rows = [r for r in simulated_rows("robodojo") if r["group"] == "Generalization"]
    one, two = evaluation.programs("robodojo")[0].scenarios[::2][:2]
    sample = []
    for r in rows:
        task = r["task"].removesuffix("_random")
        if task == one.task:
            sample.append(dict(r, successes=25, score_sum=25.0))
        elif task == two.task and r["seed"] == 0:
            sample.append(dict(r, score_sum=12.5))
    [native] = evaluation.native(sample)
    assert native["filled"] == 4 and native["required"] == 126
    assert len(native["weights"]) == 3
    dimension = native["groups"][0]
    # Seed 0 has two complete tasks, seeds 1 and 2 have only one each.
    assert dimension["success_rate"] == pytest.approx((0.5 + 1 + 1) / 3)
    assert dimension["mean_score"] == pytest.approx((0.75 + 1 + 1) / 3)
    assert dimension["success_std"] == pytest.approx(2**0.5 / 6)
    assert dimension["score_std"] == pytest.approx(2**0.5 / 12)
    assert all(g["success_rate"] is None for g in native["groups"][1:])
    [partial] = evaluation.native(sample[:1])
    assert partial["filled"] == 0 and partial["cells"][0]["valid"] == 25
    assert partial["groups"][0]["mean_score"] is None
    alternative = Version(version_id="other", sha256="e" * 64)
    reference, other = evaluation.native([sample[0], dict(sample[1], weights=alternative)])
    assert reference["reference"] and not other["reference"]
    assert reference["filled"] == other["filled"] == 0


def test_comparison_respects_native_seed_screening_and_prefixes(staged_evaluation, site):
    install = staged_evaluation[0]
    first = install(site, "robotwin", 0, "one")
    second = install(site, "robotwin", 0, "two")
    _, body = matrix(site, (first,))
    case = body.cases[0]
    cfg = first.request(case).config
    other = second.request(case.model_copy(update={"retain": 3})).config
    failed = Measurement(
        success=False,
        score=0.0,
        instruction="demo",
        frame_count=250,
        observation_count=251,
        requests=5,
        seconds=2.5,
        native_seed=100002,
        screened=2,
        next_seed=100003,
    )
    assert comparison_key(cfg, [failed]) == comparison_key(other, [failed])
    changed = failed.model_copy(update={"native_seed": 100003, "screened": 3, "next_seed": 100004})
    assert comparison_key(cfg, [failed]) != comparison_key(other, [changed])
    output = summarize([({"benchmark": "robotwin", "failure": "interrupted"}, cfg, [failed])])
    [row] = output["runs"]
    assert row["missing"] == 99 and row["native_failures"] == 1 and row["screened"] == 2
    assert output["native"][0]["filled"] == 0
    profile = install(site, "libero", 7, "parallel")
    _, request = matrix(site, (profile,))
    vector = profile.request(request.cases[0]).config
    with pytest.raises(Conflict, match="measurement"):
        summarize([({"benchmark": "libero"}, vector, [failed])])


@pytest.mark.parametrize("restored", [True, False])
def test_restage_candidate_preserves_approved_storage(
    tmp_path, monkeypatch, site, staged_evaluation, restored
):
    import json
    import sys

    from tools.evaluation import inventory, main
    from workbench.storage.content import read_catalog

    install, _, original = staged_evaluation
    profile = install(site)
    base = original / profile.inputs.directory
    index = base / "libero/wb-inventory.json"
    config = tmp_path / "site"
    config.mkdir()
    (config / "trial.json").write_bytes(site.canonical_bytes())
    objects = dict(stage="t", final="f", prefix="nested/key")
    doc = dict(format="workbench-catalog/1", objects=objects, entries={}) if restored else {}
    (config / "catalog.json").write_text(json.dumps(doc))
    selection = tmp_path / "selection.json"
    selection.write_text(
        json.dumps(
            [
                dict(
                    benchmark="libero",
                    directory=base.name,
                    seed=7,
                    minimum_mib=profile.minimum_mib,
                    simulation=profile.inputs.images["benchmark"],
                    environment=profile.inputs.inventory.index.sha256,
                    weights=inventory(base / "input").digest(),
                )
            ]
        )
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["evaluation", str(selection), "--config", str(config), "--inputs", str(original)],
    )
    main()
    main()
    entries, mapping = read_catalog(config / "catalog.candidate.json")
    assert len(entries) == 6 and (mapping.model_dump() if mapping else None) == (
        objects if restored else None
    )
    assert Trial.model_validate_json(
        (config / "trial.candidate.json").read_bytes()
    ).evaluations == (profile,)
    assert (config / "trial.json").read_bytes() == site.canonical_bytes()
    assert index.exists()


@pytest.mark.parametrize("key", ["libero", "robotwin", "robocasa"])
def test_installed_production_and_evaluation_keep_distinct_materials(
    site, staged_evaluation, staged_demonstration, tmp_path, key
):
    install_eval, catalog, root = staged_evaluation
    profile = install_eval(site, key, 0 if key == "robotwin" else 7)
    plan, install = staged_demonstration(site, key)
    before = len(catalog)
    with pytest.raises(ValueError, match="production materials"):
        install(plan.model_copy(update={"environment": "0" * 64}))
    assert len(catalog) == before
    native = install()
    assert native == install() and len(catalog) == before + 6
    candidate = Trial.model_validate_json(
        site.model_copy(
            update={"evaluations": (profile,), "production": (native,)}
        ).canonical_bytes()
    )
    bundle = candidate.bundle(native.request)
    assert bundle == native.inputs and bundle.directory != profile.inputs.directory
    cache = tmp_path / "ready"
    cache.mkdir()
    assert prepare(bundle, root, cache) == "prepared"
    assert prepare(bundle, root, cache) == "reused"
    prepared = cache / bundle.digest()
    assert not (prepared / "input").exists()
    job = specification(candidate, "run", "attempt", False, start=0, production=native)
    sim, data = job["spec"]["template"]["spec"]["containers"]
    env = {row["name"]: row.get("value") for row in sim["env"]}
    assert sim["command"][-1] == "workers.benchmarks.produce"
    assert data["command"][-1] == "workers.data.production"
    assert sim["resources"]["claims"] and "claims" not in data["resources"]
    assert sim["resources"]["limits"] == {"cpu": "4", "memory": "16Gi"}
    if key == "libero":
        assert (
            not bundle.inventory and (prepared / key / "scripts/collect_demonstration.py").exists()
        )
        assert "/app/third_party/libero" in env["PYTHONPATH"]
        return
    if key == "robotwin":
        assert env["VK_ICD_FILENAMES"].endswith("/nvidia_icd.json")
        assert "/app/robotwin" in env["PYTHONPATH"] and (prepared / key / "demo_clean.yml").exists()
    else:
        assert env["MUJOCO_GL"] == "egl" and (prepared / key / "source.hdf5").exists()
        assert (prepared / key / "parent.json").exists()
    assert bundle.inventory.index.sha256 == native.request.config.environment.sha256
    assert [p.read_bytes() for p in prepared.rglob("scene.xml")] == [b"asset"]
    changed = candidate.model_dump(mode="json")
    changed["production"][0]["request"]["config"]["environment"]["sha256"] = "f" * 64
    import json

    with pytest.raises(ValueError, match="production binding"):
        Trial.model_validate_json(json.dumps(changed))
    path = bundle.origin(root) / bundle.inventory.index.path
    path.write_text("{}")
    with pytest.raises(ValueError):
        install()
    with pytest.raises(ValueError):
        prepare(bundle, root, cache)


def test_production_rejects_scene_or_parent_from_another_recipe(
    site, staged_evaluation, staged_demonstration
):
    _, catalog, root = staged_evaluation
    plan, install = staged_demonstration(site, "robocasa")
    with pytest.raises(ValueError, match="task, instruction"):
        install(plan.model_copy(update={"instruction": "another task"}))
    recipe = plan.recipe.model_copy(update={"parent": "train-2"})
    with pytest.raises(ValueError, match="training provenance"):
        install(plan.model_copy(update={"recipe": recipe}))
    assert not catalog


@pytest.mark.parametrize("suffix", ["bddl", "pruned_init"])
def test_staging_checks_the_last_libero_scene_before_sealing(site, staged_evaluation, suffix):
    install, catalog, folder = staged_evaluation
    last = evaluation.programs("libero")[0].scenarios[-1]
    # The installer supplies a matching digest for this incomplete tree.
    with pytest.raises(ValueError, match="incomplete LIBERO scenes"):
        install(site, omit=f"{last.task}.{suffix}")
    assert not catalog and not (folder / "candidate/libero/wb-inventory.json").exists()


@pytest.mark.parametrize(
    ("key", "seed", "omit"),
    [
        ("robodojo", 0, "2/align_blocks_0.json"),
        ("robotwin", 0, "assets/embodiments/aloha-agilex/config.yml"),
        ("robotwin", 0, "assets/objects/scene.glb"),
        ("robocasa", 7, "objects/kitchen/model.xml"),
    ],
)
def test_staging_rejects_incomplete_native_inputs_before_sealing(
    site, staged_evaluation, key, seed, omit
):
    install, catalog, folder = staged_evaluation
    # A freshly computed manifest can agree with an incomplete copy.
    with pytest.raises(ValueError, match="incomplete"):
        install(site, key, seed, omit=omit)
    assert not catalog and not (folder / "candidate" / key / "wb-inventory.json").exists()


def test_matching_paths_cannot_substitute_changed_dojo_layouts(site, staged_evaluation):
    from tools.evaluation import inventory

    install, _, original = staged_evaluation
    profile = install(site, "robodojo", 1)
    provider = original / "candidate/robodojo"
    (provider / evaluation.ROBODOJO_LAYOUT_ROOT / "1/align_blocks_0.json").write_text('{"new":1}')
    with pytest.raises(ValueError, match="wrong revision"):
        evaluation.validate_scenes(profile.program, inventory(provider))
