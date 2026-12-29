"""Publication boundaries and native score semantics without simulator dependencies."""

from types import SimpleNamespace

import pytest

from contracts.artifacts import Batch, Checkpoint, Measurement, Member, Result, Source
from contracts.artifacts.evaluation import check_results


def sample(task, provider, success, steps, score):
    scenario = SimpleNamespace(seed=7, max_steps=100)
    plan = SimpleNamespace(benchmark=provider, scenario=scenario, vectorized=False, retain=None)
    cfg = SimpleNamespace(evaluation=plan, work=[task.config.work[0]])
    attachments = tuple(
        Member(path="episode-0." + ext, size=8, sha256="f" * 64) for ext in ("json", "mp4")
    )
    measurement = Measurement(
        success=success,
        score=score,
        instruction="Stack the bowls.",
        frame_count={
            "libero": steps,
            "robotwin": steps + int(success),
            "robocasa": 1 + steps // 2,
            "robodojo": steps + 1,
        }[provider],
        observation_count=steps + 1,
        requests=(steps - 1) // (50 if provider in ("robodojo", "robotwin") else 5) + 1,
        seconds=1.0,
        native_seed=7 if provider == "libero" else 100002 if provider == "robotwin" else None,
        next_seed=100003 if provider == "robotwin" else None,
        screened=2 if provider == "robotwin" else None,
    )
    row = Result(
        work_id="episode-0",
        steps=steps,
        native_result="success" if success else "native_failure",
        termination="terminated" if success else "truncated",
        measurement=measurement,
        trajectory=None,
        source=Source(
            version=task.config.environment,
            member=attachments[0],
            episode=0,
            first_step=0,
            stop_step=steps,
        ),
    )
    batch = Batch(
        schema_version="artifacts/1",
        binding=task.binding,
        batch_index=0,
        results=(row,),
        attachments=attachments,
        metadata=(),
        checkpoints=(Checkpoint(role="benchmark", work_id=row.work_id, steps=steps),),
        next_work_id=None,
    )
    return cfg, batch


@pytest.mark.parametrize("provider", ["libero", "robocasa", "robotwin", "robodojo"])
def test_success_is_full_credit_and_failures_keep_native_semantics(task, provider):
    for steps in (1, 5, 6, 50, 51, 100):
        cfg, batch = sample(task, provider, True, steps, 1.0)
        check_results(cfg, (), batch)
    cfg, batch = sample(task, provider, False, 100, 0)
    check_results(cfg, (), batch)
    for success, steps, score in [(True, 20, 0.75), (False, 101, 0), (True, 101, 1)]:
        cfg, batch = sample(task, provider, success, steps, score)
        with pytest.raises(ValueError):
            check_results(cfg, (), batch)
    for steps, score in [(99, 0), (1, 0.25), (100, 0.75)]:
        cfg, batch = sample(task, provider, False, steps, score)
        if provider == "robodojo":
            check_results(cfg, (), batch)
        else:
            with pytest.raises(ValueError):
                check_results(cfg, (), batch)


@pytest.mark.parametrize("provider", ["libero", "robocasa", "robotwin", "robodojo"])
def test_clock_frame_counts_termination_and_unrequested_trace_are_bound(task, provider):
    cfg, batch = sample(task, provider, True, 51, 1.0)
    row = batch.results[0]
    m = row.measurement
    for bad in (
        {"termination": "truncated"},
        {"native_result": "native_failure"},
        {"source": row.source.model_copy(update={"episode": 1})},
        *(
            {"measurement": m.model_copy(update={k: getattr(m, k) + 1})}
            for k in ("requests", "frame_count", "observation_count")
        ),
    ):
        with pytest.raises(ValueError):
            check_results(
                cfg, (), batch.model_copy(update={"results": (row.model_copy(update=bad),)})
            )
    extra = Member(path="episode-1.npz", size=100, sha256="f" * 64)
    with pytest.raises(ValueError, match="trace"):
        check_results(
            cfg, (), batch.model_copy(update={"attachments": (*batch.attachments, extra)})
        )


def test_vector_cannot_be_split_or_follow_an_earlier_commit(task):
    cfg, batch = sample(task, "libero", True, 51, 1.0)
    cfg.evaluation.vectorized = True
    cfg.work *= 20
    with pytest.raises(ValueError, match="boundary"):
        check_results(cfg, (), batch)
    vector = batch.model_copy(update={"results": batch.results * 20})
    with pytest.raises(ValueError, match="boundary"):
        check_results(cfg, (batch,), vector)
