"""Evaluation evidence rules shared by submission and the CPU publisher."""

import json

from contracts.artifacts import Measurement


def measure(record):
    skipped = record.get("skipped")
    return Measurement(
        success=record["success"],
        score=record["score"],
        instruction=record["instruction"],
        frame_count=record["frame_count"],
        observation_count=record["observation_count"],
        requests=record["requests"],
        seconds=record["timing"]["seconds"],
        native_seed=record.get("native_seed"),
        next_seed=record.get("next_seed"),
        screened=len(skipped) if skipped is not None else None,
    )


def check_record(payload, batch, result, config):
    row = json.loads(payload)
    plan = config.evaluation
    expected = dict(
        plan.scenario.model_dump(),
        index=result.source.episode,
        work_id=result.work_id,
        weights=config.policy.weights.sha256,
    )
    measurement = result.measurement
    if plan.benchmark == "robotwin":
        start = measurement.native_seed - measurement.screened
        expected["start_seed"] = start
        if [skip["seed"] for skip in row["skipped"]] != list(range(start, measurement.native_seed)):
            raise ValueError("noncontiguous seed screening")
    if (
        measure(row) != measurement
        or row["steps"] != result.steps
        or row["binding"] != batch.binding.model_dump(mode="json")
        or row["benchmark"] != plan.benchmark
        or row["vectorized"] is not plan.vectorized
        or row["episode"] != result.source.episode
        or row["work_id"] != result.work_id
        or row["case"] != expected
    ):
        raise ValueError("native document disagrees with the committed result")


def check_results(config, history, batch):
    plan = config.evaluation
    if not plan:
        if any(item.measurement is not None for item in batch.results):
            raise ValueError("unexpected evaluation evidence")
        return
    provider = plan.benchmark
    start = sum(len(entry.results) for entry in history)
    if len(batch.results) != (len(config.work) if plan.vectorized else 1):
        raise ValueError("unexpected evaluation boundary")
    attachments = {m.path: m for m in batch.attachments}
    previous = history[-1].results[-1].measurement if history else None
    for index, item in enumerate(batch.results, start):
        steps = item.steps
        m = item.measurement
        if not m or steps > plan.scenario.max_steps:
            raise ValueError("missing native measurement or invalid task horizon")
        stride = 50 if provider in ("robotwin", "robodojo") else 5
        frames = {
            "libero": steps,
            "robocasa": steps // 2 + 1,
            "robotwin": steps + int(m.success),
            "robodojo": steps + 1,
        }[provider]
        if (
            m.frame_count != frames
            or m.observation_count != steps + 1
            or m.requests != (steps + stride - 1) // stride
            or (provider != "robodojo" and m.score != float(m.success))
            or item.native_result != ("success" if m.success else "native_failure")
            or (item.termination == "terminated") != m.success
            or (not m.success and provider != "robodojo" and steps != plan.scenario.max_steps)
        ):
            raise ValueError("inconsistent score, termination, frames or actions")
        if provider == "robotwin":
            seed = 100000 if previous is None else previous.next_seed
            if (
                m.screened is None
                or m.native_seed != seed + m.screened
                or m.native_seed >= 105000
                or m.next_seed != m.native_seed + 1
            ):
                raise ValueError("inconsistent native seed cursor")
        elif provider == "libero":
            if (
                m.native_seed != plan.scenario.seed + index
                or m.next_seed is not None
                or m.screened is not None
            ):
                raise ValueError("unexpected LIBERO vector seed")
        elif any(v is not None for v in (m.native_seed, m.next_seed, m.screened)):
            raise ValueError("unexpected seed screening")
        keep = index == plan.retain
        base = item.work_id
        source = ".json" if not keep else ".zip" if provider == "robotwin" else ".npz"
        paths = {base + ext for ext in (source, ".json", ".mp4")}
        if keep and provider == "libero":
            paths.add(base + "-initial.npz")
        if (
            not paths.issubset(attachments)
            or any(not attachments[p].size for p in paths)
            or attachments[base + ".json"].size > 2**20
            or item.source.member != attachments[base + source]
            or bool(item.trajectory) != (keep and provider != "robotwin")
            or not keep
            and any(base + ext in attachments for ext in (".zip", ".npz", "-initial.npz"))
        ):
            raise ValueError("missing or unexpected evaluation artifacts")
        previous = m
