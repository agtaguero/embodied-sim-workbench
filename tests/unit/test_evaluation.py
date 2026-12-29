"""Trusted profiles, matrix expansion, resource checks and cursor invariants."""

import pytest

from contracts import Version
from contracts.api import Manifest
from contracts.api.evaluation import Choice, Selection
from contracts.api.trial import Inputs, Trial
from contracts.artifacts import Member
from workbench.benchmarks import evaluation, libero
from workbench.execution.evaluations import comparison_key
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
    job = specification(candidate, "run", "attempt", False, start=0, evaluation=profiles[0])
    pod = job["spec"]["template"]["spec"]
    assert len(pod["containers"]) == 2 and pod["resourceClaims"][0]["name"] == "gpu"
    for c in pod["containers"]:
        assert c["command"][-1].endswith(".evaluate") and c["resources"]["claims"] == [
            {"name": "gpu"}
        ]
        assert c["image"] == profiles[0].inputs.images[c["name"]]
        assert not any(k["name"] == "code" for k in c["volumeMounts"])
    with pytest.raises(ValueError):
        specification(site, "a", "b", False, evaluation=profiles[0])


def test_inventory_corruption_and_model_comparison(staged_evaluation, site, tmp_path):
    install, _, folder = staged_evaluation
    p = install(site)
    other = install(site, name="fine-tuned")
    activated, body = matrix(site, (p,))
    selected = body.cases[0].model_copy(update={"count": 1, "retain": 0})
    request = p.request(selected)
    assert activated.retained(request) == ("episode-0",)
    assert comparison_key(request.config) == comparison_key(other.request(selected).config)
    assert comparison_key(request.config) != comparison_key(p.request(body.cases[0]).config)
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
