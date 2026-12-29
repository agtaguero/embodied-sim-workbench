"""Standalone LIBERO scheduling checks without simulator or policy dependencies."""

import pytest

from workers.benchmarks import libero_eval as native


def cases():
    return [
        dict(
            group="libero_10",
            task="test",
            seed=7,
            max_steps=600,
            index=i,
            weights="expected",
            work_id=f"episode-{i}",
        )
        for i in range(20)
    ]


def test_vector_rejects_missing_or_reordered_slots(tmp_path):
    plan = cases()
    for items in (plan[:-1], plan[::-1], [plan[0]] * 20):
        with pytest.raises(ValueError, match="slots"):
            native.run_vector(items, pytest.fail, tmp_path)


@pytest.mark.parametrize(
    "override",
    [
        dict(seed=8),
        dict(seed=7.0),
        dict(index=True),
        dict(index=20),
        dict(max_steps=520),
        dict(group="libero_90"),
        dict(group="libero_spatial"),
        dict(task="other"),
        dict(weights="different"),
        dict(work_id="../unsafe"),
        dict(work_id="episode-0"),
    ],
)
def test_protocol_and_output_are_bound_before_importing_simulator(override):
    plan = cases()
    plan[-1].update(override)
    with pytest.raises(ValueError, match="standalone"):
        native._validate(plan, False)


def test_retention_selection_cannot_escape_batch():
    plan = cases()
    assert native._validate(plan, False) == set()
    assert len(native._validate(plan, True)) == 20
    assert native._validate(plan, {"episode-3"}) == {"episode-3"}
    with pytest.raises(ValueError, match="retention"):
        native._validate(plan, {"episode-20"})
