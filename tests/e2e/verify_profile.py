"""Read back a completed timing probe in the isolated readback image."""

import json
import os
import re
import sys
from pathlib import Path

from profile_libero import assignment, manifest

from contracts.api import Manifest
from contracts.artifacts import Member
from contracts.execution import Assignment
from workbench.benchmarks.schedule import Episode, Profile
from workers.common.session import canonical, digest


def events(path, kind):
    for line in path.read_text().splitlines():
        if line.startswith('{"event":'):
            record = json.loads(line)
            if record["event"] == kind:
                yield record


def check_movie(path, steps):
    import av

    with av.open(str(path)) as movie:
        count = 0
        if movie.streams.video[0].average_rate != 20:
            raise ValueError("unexpected preview frequency")
        for frame in movie.decode(video=0):
            if (frame.width, frame.height) != (256, 256):
                raise ValueError("unexpected preview size")
            pixels = frame.to_ndarray()
            if count == 0:
                first = pixels.copy()
            count += 1
        if count != steps or (steps > 1 and (pixels == first).all()):
            raise ValueError("incomplete or static preview")


def verify(plan_path, data, root):
    plan = json.loads(plan_path.read_bytes())
    completed = json.loads((root / "completed.json").read_bytes())
    if digest(canonical(plan)) != completed["manifest"] or plan != manifest(plan["config"], data):
        raise ValueError("changed sample or materials")
    status = json.loads((root / "pod.json").read_bytes())
    expected_images = {p["role"]: p["image_sha256"] for p in plan["config"]["participants"]}
    images = {
        c["name"]: c["imageID"].split("@sha256:")[-1]
        for c in status["containerStatuses"]
        if c["state"]["terminated"]["exitCode"] == 0 and not c["restartCount"]
    }
    if status["phase"] != "Succeeded" or images != expected_images:
        raise ValueError("unsuccessful or unexpected Pod")
    os.environ["POD_UID"] = completed["pod"]
    policy = root / "policy.log"
    forwards = [(e["work"], e["step"]) for e in events(policy, "forward")]
    outcomes = list(events(root / "benchmark.log", "episode"))
    if len(outcomes) != len(plan["tasks"]):
        raise ValueError("incomplete simulator trace")
    expected = []
    resets = set()
    samples = []
    for i, row in enumerate(plan["tasks"]):
        prompt = re.sub(r"^.*SCENE\d+_", "", row["name"]).replace("_", " ")
        job = Assignment.model_validate_json(canonical(assignment(plan, row, prompt, i)))
        name = job.config.work[0].work_id
        score = root / (name + ".json")
        movie = root / (name + ".mp4")
        raw = json.loads(score.read_bytes())
        logged = {k: v for k, v in outcomes[i].items() if k not in {"event", "at"}}
        timing = json.loads((root / (name + ".timing")).read_bytes())
        if (
            canonical(raw) != canonical(logged)
            or timing["binding"] != job.binding.config_sha256
            or timing["work"] != name
            or raw["episode"] != i
            or raw["work_id"] != name
            or raw["reset_id"] in resets
            or raw["replan_steps"] != 5
            or raw["remaining_actions_discarded"] != (-raw["steps"]) % 5
            or timing["states"] < 20
        ):
            raise ValueError(f"unexpected assignment or native outcome for {name}")
        resets.add(raw["reset_id"])
        expected.extend((name, step) for step in range(0, raw["steps"], 5))
        check_movie(movie, raw["steps"])
        samples.append(
            Episode(
                suite=row["suite"],
                task=row["name"],
                steps=raw["steps"],
                success=raw["success"],
                engine_done=raw["engine_done"],
                calls=tuple(timing["calls"]),
                seconds=timing["seconds"],
                wall=timing["wall"],
                reset=timing["reset"],
                recording=timing["recording"],
                score_bytes=score.stat().st_size,
                video_bytes=movie.stat().st_size,
            )
        )
    if forwards != expected:
        raise ValueError("observed policy calls differ from the simulator trace")
    evidence = Manifest(members=tuple(Member.measure(root, p.name) for p in sorted(root.iterdir())))
    return Profile(
        schema_version="libero-profile/1",
        manifest=completed["manifest"],
        evidence=evidence.digest(),
        weights=plan["config"]["policy"]["weights"]["sha256"],
        cold=completed["cold"],
        concurrency=1,
        samples=tuple(samples),
    )


if __name__ == "__main__":
    print(verify(*(Path(p) for p in sys.argv[1:])).model_dump_json())
