"""Evaluation evidence rules shared by submission and the CPU publisher."""

import json
import re
from hashlib import sha256

from contracts.artifacts import Measurement

# RoboTwin 11702113, scripts/eval_policy_xpolicylab.py::run_one_batch_episode.
_TWIN_SKIP_REASONS = ("unstable", "expert_error", "expert_failed", "setup_error")


def _scene_sha256(record):
    """Bind reproducible scene inputs independently of the model and its outcome."""
    provider = record["benchmark"]
    if provider == "libero":
        return record["initial_sha256"]
    if provider == "robodojo":
        return record["layout_sha256"]
    if provider == "robocasa":
        kitchen = [record[k] for k in ("split", "layout_id", "style_id")]
        return sha256(json.dumps(kitchen, separators=(",", ":")).encode()).hexdigest()
    if provider == "robotwin":
        # The accepted expert-screened seed is already persisted as native_seed.
        return None
    raise ValueError("unknown native benchmark")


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
        scene_sha256=_scene_sha256(record),
        initial_state_sha256=record.get("initial_state_sha256"),
        native_seed=record.get("native_seed"),
        next_seed=record.get("next_seed"),
        screened=len(skipped) if skipped is not None else None,
    )


def _counter(row, name):
    value = row.get(name) if isinstance(row, dict) else None
    if type(value) is not int or value < 0:
        raise ValueError(f"invalid native {name}")
    return value


def _stride(provider):
    return 50 if provider in ("robotwin", "robodojo") else 5


def _check_native(row, provider, index, steps):
    # Every inference supplies a full chunk but only the executed prefix is recorded.
    stride = _stride(provider)
    if (
        _counter(row, "replan_steps") != stride
        or _counter(row, "remaining_actions_discarded") != (-steps) % stride
    ):
        raise ValueError("inconsistent native action chunk")
    if provider == "libero":
        if (
            _counter(row, "settled_ns") - _counter(row, "first_decision_ns") != 250_000_000
            or row.get("engine_done") is not False
            or not re.fullmatch("[a-f0-9]{64}", row.get("initial_sha256", ""))
        ):
            raise ValueError("invalid LIBERO initial state, settling clock or termination")
    elif provider == "robotwin":
        if _counter(row, "physics_steps") < steps:
            raise ValueError("invalid RoboTwin physics clock")
    elif provider == "robodojo":
        if (
            _counter(row, "layout_id") != index
            or not re.fullmatch("[a-f0-9]{64}", row.get("layout_sha256", ""))
            or _counter(row, "physics_steps") != steps * 10
        ):
            raise ValueError("invalid RoboDojo layout or physics clock")
    elif provider == "robocasa":
        if row.get("split") != "pretrain":
            raise ValueError("unexpected RoboCasa365 split")
        if "initial_state_sha256" in row and row["initial_state_sha256"] is None:
            raise ValueError("invalid RoboCasa365 initial state fingerprint")
        for field in ("layout_id", "style_id", "initial_simulation_ns"):
            _counter(row, field)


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
    _check_native(row, plan.benchmark, result.source.episode, result.steps)
    if plan.benchmark == "robotwin":
        if (plan.scenario.group, row.get("instruction_type")) not in (
            ("demo_clean", "seen"),
            ("demo_randomized", "unseen"),
        ):
            raise ValueError("unexpected RoboTwin instruction type")
        start = measurement.native_seed - measurement.screened
        expected["start_seed"] = start
        skipped = row.get("skipped")
        if not isinstance(skipped, list) or any(
            _counter(skip, "seed") != start + n or skip.get("reason") not in _TWIN_SKIP_REASONS
            for n, skip in enumerate(skipped)
        ):
            raise ValueError("invalid RoboTwin seed screening")
    observed = measure(row)
    if measurement.scene_sha256 is None:
        # Older workers can still finish their pinned upload. The report excludes
        # any comparison that would need an unrecorded scene identity.
        observed = observed.model_copy(update={"scene_sha256": None})
    if (
        observed != measurement
        or _counter(row, "steps") != result.steps
        or row["binding"] != batch.binding.model_dump(mode="json")
        or row["benchmark"] != plan.benchmark
        or row["vectorized"] is not plan.vectorized
        or _counter(row, "episode") != result.source.episode
        or row["work_id"] != result.work_id
        or row["case"] != expected
        or any(type(row["case"][k]) is not type(v) for k, v in expected.items())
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
    count = 20 if plan.vectorized else 1
    if len(batch.results) != count or start + count > len(config.work):
        raise ValueError("unexpected evaluation boundary")
    attachments = {m.path: m for m in batch.attachments}
    traces = set()
    previous = history[-1].results[-1].measurement if history else None
    for index, item in enumerate(batch.results, start):
        steps = item.steps
        m = item.measurement
        if not m or steps > plan.scenario.max_steps:
            raise ValueError("missing native measurement or invalid task horizon")
        if m.initial_state_sha256 is not None and (provider != "robocasa" or not m.scene_sha256):
            raise ValueError("unexpected initial simulation state evidence")
        stride = _stride(provider)
        frames = {
            "libero": steps,
            "robocasa": steps // 2 + 1,
            "robotwin": steps + int(m.success),
            "robodojo": steps + 1,
        }[provider]
        if (
            item.source.episode != index
            or m.frame_count != frames
            or m.observation_count != steps + 1
            or m.requests != (steps + stride - 1) // stride
            # RoboDojo assigns 1.0 to success. Only failures can earn partial credit.
            or ((m.success or provider != "robodojo") and m.score != float(m.success))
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
        traces.update(p for p in paths if p.endswith((".npz", ".zip")))
        if (
            not paths.issubset(attachments)
            or any(not attachments[p].size for p in paths)
            or attachments[base + ".json"].size > 2**20
            or item.source.member != attachments[base + source]
            or bool(item.trajectory) != (keep and provider != "robotwin")
        ):
            raise ValueError("missing or unexpected evaluation artifacts")
        previous = m
    if {p for p in attachments if p.endswith((".npz", ".zip"))} != traces:
        raise ValueError("unexpected native trace attachment")
