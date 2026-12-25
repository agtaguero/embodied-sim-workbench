import json
import math

import pytest
from pydantic import TypeAdapter, ValidationError

from contracts.execution import (
    ActionChunk,
    Assignment,
    Cancel,
    ExecutionMessage,
    Observation,
    Progress,
    RunConfig,
    Step,
)


def test_bound_messages(task):
    common = dict(binding=task.binding, schema_version="execution/1")
    progress = Progress(
        **common, kind="progress", role="benchmark", sequence=1, phase="running", completed=0
    )
    cancel = Cancel(**common, kind="cancel", reason="user")
    cursor = Step(work_id="trial-0", reset_id="epoch-2", step=0)
    observation = Observation(**common, kind="observation", cursor=cursor, payload_sha256="1" * 64)
    chunk = ActionChunk(
        **common,
        kind="actions",
        cursor=cursor,
        observation_sha256="1" * 64,
        actions=((0.0,) * 7,) * 10,
    )
    codec = TypeAdapter(ExecutionMessage)
    for message in (task, progress, cancel, observation, chunk):
        assert codec.validate_json(message.canonical_bytes()) == message
    chunk.check_response(task, observation)
    for key, value in (("work_id", "trial-1"), ("reset_id", "epoch-1"), ("step", 1)):
        with pytest.raises(ValueError, match="stale"):
            chunk.model_copy(
                update={"cursor": cursor.model_copy(update={key: value})}
            ).check_response(task, observation)
    for update in (
        {"actions": chunk.actions[:9]},
        {"actions": ((0.0,) * 6,) * 10},
        {"observation_sha256": "2" * 64},
        {"binding": task.binding.model_copy(update={"attempt_id": "other"})},
    ):
        with pytest.raises(ValueError):
            chunk.model_copy(update=update).check_response(task, observation)
    with pytest.raises(ValidationError):
        ActionChunk(
            **common,
            kind="actions",
            cursor=cursor,
            observation_sha256="1" * 64,
            actions=((math.inf,),),
        )


@pytest.mark.parametrize("field", ["unit", "mode", "meaning", "frame"])
def test_digest_binds_action_semantics(task, field):
    raw = task.model_dump(mode="json")
    config = raw["config"]
    config["layout"]["actions"][0][field] = "velocity" if field == "mode" else "different"
    assert RunConfig.model_validate_json(json.dumps(config)).digest() != task.binding.config_sha256
    with pytest.raises(ValidationError, match="configuration digest"):
        Assignment.model_validate_json(json.dumps(raw))


def test_config_is_order_independent_for_keys_only(task):
    raw = task.config.model_dump(mode="json")
    restored = RunConfig.model_validate_json(json.dumps(raw, sort_keys=True, indent=4))
    assert restored.digest() == task.binding.config_sha256
    raw["work"].reverse()
    assert RunConfig.model_validate_json(json.dumps(raw)).digest() != task.binding.config_sha256
    raw["policy"]["compilation"] = "changed"
    raw["work"].reverse()
    assert RunConfig.model_validate_json(json.dumps(raw)).digest() != task.binding.config_sha256


@pytest.mark.parametrize(
    "case", ["version", "field", "duplicate", "missing", "fps", "policy", "shape", "participant"]
)
def test_invalid_task(task, case):
    raw = task.model_dump(mode="json")
    config = raw["config"]
    match case:
        case "version":
            raw["schema_version"] = "execution/2"
        case "field":
            raw["command"] = "unknown"
        case "duplicate":
            config["work"].append(config["work"][0])
        case "missing":
            del config["environment"]
        case "fps":
            config["layout"]["fps"] = True
        case "policy":
            config["action_source"] = "operator"
        case "participant":
            config["participants"].pop()
        case "shape":
            config["layout"]["actions"] = []
    with pytest.raises(ValidationError) as exc:
        Assignment.model_validate_json(json.dumps(raw))
    assert "configuration digest" not in str(exc.value)
