import json
import sys
from collections import Counter

import pytest
from pydantic import ValidationError

from workbench.benchmarks.libero_tasks import LIBERO_TASKS, OPENPI_LIMITS
from workbench.benchmarks.protocols import LIBERO_WEIGHTS
from workbench.benchmarks.schedule import (
    Budget,
    Episode,
    Profile,
    main,
    scenario,
    schedule,
)


def test_native_counts_exclude_examples_and_unmeasured_groups():
    report = schedule()
    targets = report["required"]
    assert {name: group["episodes"] for name, group in targets.items()} == {
        "LIBERO": 800,
        "RoboTwin": 10000,
        "RoboCasa365": 2500,
        "RoboDojo": 6300,
    }
    assert report["required_episodes"] == 19600
    assert report["openpi_example"]["episodes"] == 2000
    assert report["serial_libero"] is None and all(
        v is None for v in report["official_hours"].values()
    )
    for protocol in targets.values():
        assert protocol["pending"]
        assert len(protocol["source"]) == 40
        assert protocol["episodes"] == sum(c["repetitions"] for c in protocol["cases"])
        for row in protocol["cases"]:
            assert len(row["weights"]) == 64 and row["max_steps"] > 0
    assert Counter(c["group"] for c in targets["RoboTwin"]["cases"]) == {
        "demo_clean": 50,
        "demo_randomized": 50,
    }
    assert Counter(c["group"] for c in targets["RoboCasa365"]["cases"]) == {
        "atomic_seen": 18,
        "composite_seen": 16,
        "composite_unseen": 16,
    }
    cases = targets["LIBERO"]["cases"]
    assert len(cases) == 40 and {c["max_steps"] for c in cases} == {600}
    assert {c["max_steps"] for c in report["openpi_example"]["cases"]} == {220, 280, 300, 520}


def test_dojo_variant_pairs_and_checkpoint_seeds_are_not_interchangeable():
    rows = schedule()["required"]["RoboDojo"]["cases"]
    assert len(rows) == 54 * 3 and len({c["weights"] for c in rows}) == 3
    for seed in range(3):
        subset = {r["task"]: r for r in rows if r["seed"] == seed}
        assert len({r["weights"] for r in subset.values()}) == 1
        assert len(subset) == 54
        assert len([k for k in subset if k.endswith("_random")]) == 12
        for name, row in subset.items():
            if name.endswith("_random"):
                assert (
                    row["repetitions"] == subset[name.removesuffix("_random")]["repetitions"] == 25
                )
            elif name + "_random" not in subset:
                assert row["repetitions"] == 50


@pytest.fixture
def profile():
    return Profile(
        schema_version="libero-profile/1",
        manifest="a" * 64,
        evidence="b" * 64,
        weights=LIBERO_WEIGHTS,
        concurrency=1,
        cold=20.0,
        samples=tuple(
            Episode(
                suite=suite,
                task=name,
                steps=6,
                success=i != 0,
                engine_done=i == 0,
                calls=(0.2, 0.3),
                seconds=1.0 + i,
                wall=2.0 + i,
                reset=0.2,
                recording=0.1,
                score_bytes=350,
                video_bytes=50000,
            )
            for suite, names in LIBERO_TASKS.items()
            for i, name in enumerate(names)
        ),
    )


def test_serial_estimate_counts_failures_and_amortizes_one_cold_start_per_pass(profile):
    budget = Budget(hours_per_day=1, preparation_seconds=15, handoff_seconds=5)
    report = schedule(profile, budget)
    result = report["serial_libero"]
    assert result["serial_passes"] == 20
    assert result["seconds_per_pass"] == 300
    assert result["evidence_sha256"] == profile.evidence
    assert result["observed"]["tasks"] == 40
    assert result["observed"]["successes"] == 36
    assert result["observed"]["forwards"] == 80
    assert result["observed"]["steps"] == 240
    assert result["observed"]["mean_episode_seconds"] == 5.5
    assert result["observed"]["p95_episode_seconds"] == 10
    assert result["measured_episodes_per_hour"] == 40 * 3600 / 280
    assert result["serial_hours"] == pytest.approx(20 * 300 / 3600)
    assert result["working_days"] == 2
    assert result["retained_bytes"] == 800 * 50350
    assert result["score_copy_bytes"] == 800 * 350
    assert result["staging_bytes_per_pass"] == 40 * 50350
    assert report["official_hours"]["LIBERO"] is None
    with pytest.raises(ValueError):
        scenario(profile, budget, 799)
    with pytest.raises(ValueError):
        schedule(profile)


@pytest.mark.parametrize(
    "fault", ["missing", "duplicate", "order", "weights", "concurrency", "wrong_suite"]
)
def test_partial_or_changed_profiles_are_rejected(profile, fault):
    obj = profile.model_dump(mode="json")
    rows = obj["samples"]
    if fault == "missing":
        rows.pop()
    elif fault == "duplicate":
        rows[-1] = rows[0]
    elif fault == "order":
        rows.reverse()
    elif fault == "wrong_suite":
        rows[0]["suite"] = "libero_10"
    elif fault == "weights":
        obj["weights"] = "f" * 64
    else:
        obj["concurrency"] = 2
    with pytest.raises(ValidationError):
        Profile.model_validate_json(json.dumps(obj))


@pytest.mark.parametrize(
    "fields",
    [
        {"steps": 0},
        {"steps": 221},
        {"steps": False},
        {"calls": [0.1]},
        {"success": False, "engine_done": False},
        {"reset": -1},
        {"recording": 1.5},
        {"calls": [float("nan"), 0.01]},
        {"wall": 0.9},
        {"video_bytes": 0},
    ],
)
def test_invalid_samples_do_not_enter_estimates(profile, fields):
    data = profile.samples[1].model_dump(mode="json")
    data.update(fields)
    with pytest.raises(ValidationError):
        Episode.model_validate_json(json.dumps(data))


def test_nonoverlapping_components_can_use_the_whole_episode(profile):
    row = profile.samples[0].model_dump()
    row.update(calls=(0.125, 0.375), reset=0.25, recording=0.25, seconds=1.0, wall=1.0)
    assert Episode.model_validate(row).wall == 1.0


def test_native_failure_at_step_limit_is_data(profile):
    for suite, names in LIBERO_TASKS.items():
        limit = OPENPI_LIMITS[suite]
        row = profile.samples[0].model_dump()
        row.update(
            suite=suite,
            task=names[0],
            steps=limit,
            success=False,
            engine_done=False,
            calls=(0.001,) * (limit // 5),
        )
        assert not Episode.model_validate(row).success


@pytest.mark.parametrize(
    "hours,prep,handoff", [(0, 0, 0), (25, 0, 0), (12, -1, 0), (4, 0, float("inf"))]
)
def test_invalid_operating_budget(hours, prep, handoff):
    with pytest.raises(ValidationError):
        Budget(hours_per_day=hours, preparation_seconds=prep, handoff_seconds=handoff)


def test_cli_requires_explicit_estimate_inputs(profile, tmp_path, monkeypatch, capsys):
    path = tmp_path / "profile.json"
    path.write_bytes(profile.canonical_bytes())
    args = ["schedule", "--profile", str(path)]
    monkeypatch.setattr(sys, "argv", args)
    with pytest.raises(SystemExit, match="2"):
        main()
    monkeypatch.setattr(
        sys,
        "argv",
        args + ["--hours-per-day", "8", "--preparation-seconds", "0", "--handoff-seconds", "0"],
    )
    main()
    assert (
        json.loads(capsys.readouterr().out)["serial_libero"]["profile_sha256"] == profile.digest()
    )
