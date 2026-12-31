"""Bind the original JUnit report, detached readback and tested recovery implementation."""

import json
import sys
from hashlib import sha256
from pathlib import Path
from xml.etree import ElementTree

CASES = {
    "test_daily_snapshot_guard",
    "test_target_interrupted_reservation_release",
    "test_recovery_authority_and_interrupted_release",
    "test_recovery_origin_and_media_isolation",
    "test_two_disk_daily_supplement",
    "test_snapshot_pin_cas_and_incremental",
    "test_damage_capacity_and_missing_object",
    "test_active_trial_requires_cpu_and_example_inputs",
    "test_paused_run_restore_resume",
    "test_trajectory_delivery_scope",
    "test_git_and_oci_closure",
    "test_site_rollback_installation",
    "test_storage_incident_pending_and_committed",
    "test_reviewed_abandonment_never_reopens_or_publishes",
    "test_parallel_scene_copy_retries_only_checked_content",
    "test_default_scope_for_native_batches",
    "test_multipart_readback_and_elapsed",
    "test_daily_restore_preserves_consumed_source_checkpoint",
    "test_maintenance_reads_restored_prefix",
    "test_recover_registered_training_dependency",
    "test_recover_evaluation_installations_and_history",
}


def software():
    root = Path(__file__).resolve().parents[2]
    paths = [
        f"tools/recovery/{name}.py"
        for name in (
            "__main__",
            "acceptance",
            "authority",
            "backup",
            "dependencies",
            "inspection",
            "media",
            "postgres",
            "reconcile",
            "rehearsal",
            "restore",
            "sources",
        )
    ]
    paths += [
        "src/workbench/storage/" + name
        for name in (
            "capacity.py",
            "content.py",
            "database.py",
            "objects.py",
            "001.sql",
            "002.sql",
            "003.sql",
            "004.sql",
            "005.sql",
            "006.sql",
            "007.sql",
            "008.sql",
            "009.sql",
        )
    ]
    paths.extend(
        ("tools/delivery/admission.py", "tools/delivery/storage.py", "tools/recovery/backup.sql")
    )
    paths.extend(
        (
            "tools/delivery/build.py",
            "tools/delivery/records.py",
            "tools/delivery/release.py",
            "tools/delivery/transaction.py",
            "contracts/api/trial.py",
            "contracts/api/evaluation.py",
            "contracts/api/production.py",
            "tools/evaluation.py",
            "src/workbench/benchmarks/evaluation.py",
            "src/workbench/benchmarks/production.py",
            "src/workbench/execution/runs.py",
            "src/workbench/execution/retention.py",
        )
    )
    return {path: sha256((root / path).read_bytes()).hexdigest() for path in paths}


def validate(data):
    if data["schema"] != "recovery-rehearsal/1" or data["software"] != software():
        raise ValueError("rehearsal covers a different implementation")
    suites = ElementTree.fromstring(data["junit"]).findall("testsuite")
    if len(suites) != 1:
        raise ValueError("expected the isolated recovery suite")
    suite = suites[0]
    seen = {
        c.attrib["name"]
        for c in suite.findall("testcase")
        if not any(c.find(key) is not None for key in ("error", "failure", "skipped"))
    }
    if not seen >= CASES or any(int(suite.attrib[k]) for k in ("errors", "failures", "skipped")):
        raise ValueError("missing recovery fault or scope evidence")
    # Require the original test output too. A list of successful case names
    # cannot establish whether the real storage fixtures and reader were used.
    observations = {
        c.attrib["name"]: [
            json.loads(line)
            for line in c.findtext("system-out", "").splitlines()
            if line.startswith("{")
        ]
        for c in suite.findall("testcase")
    }
    for case, scope in (
        ("test_daily_snapshot_guard", "daily"),
        ("test_two_disk_daily_supplement", "daily"),
        ("test_trajectory_delivery_scope", "data"),
        ("test_recover_evaluation_installations_and_history", "data"),
        ("test_paused_run_restore_resume", "data"),
        ("test_git_and_oci_closure", "site"),
        ("test_site_rollback_installation", "site"),
    ):
        if not any(
            row.get("scope") == scope and row.get("transfer") and row.get("tx")
            for row in observations[case]
        ):
            raise ValueError("missing rehearsal restore receipt")
    benchmarks = {"libero", "robotwin", "robocasa"}
    if not any(
        set(row.get("restored_profiles", {})) >= benchmarks
        and set(row.get("restored_production", {})) >= benchmarks
        and row.get("resumed_production")
        and row["restored_production"]["robocasa"] == row["resumed_production"]
        and row["history"] >= 3
        and row["prepared"] >= 3
        for row in observations["test_recover_evaluation_installations_and_history"]
    ):
        raise ValueError("missing restored production or evaluation history")
    if not any(
        row.get("bytes", 0) > 8 * 1024**2
        and row.get("boundary")
        and row.get("fault")
        and len(row["seconds"]["read"]) == 2
        for row in observations["test_multipart_readback_and_elapsed"]
    ):
        raise ValueError("missing rehearsal timing or multipart evidence")
    if any(data["usage_bytes"][side] <= 0 for side in ("nvme", "hdd")):
        raise ValueError("missing media accounting")
    if "restored LeRobot and OpenPI 2 batches 17 steps" not in data["readback"].splitlines():
        raise ValueError("missing detached readback")
    return sorted(seen)


if __name__ == "__main__":
    xml, reader, target = map(Path, sys.argv[1:4])
    data = dict(
        schema="recovery-rehearsal/1",
        software=software(),
        junit=xml.read_text(),
        readback=reader.read_text(),
        usage_bytes=dict(nvme=int(sys.argv[4]), hdd=int(sys.argv[5])),
    )
    validate(data)
    with target.open("x") as out:
        json.dump(data, out, sort_keys=True)
    print("rehearsal", sha256(target.read_bytes()).hexdigest())
