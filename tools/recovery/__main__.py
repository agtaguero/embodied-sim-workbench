"""Offline inspection requires just the trusted index digest and read-only archive media."""

import argparse
import json
import os
import sys
from pathlib import Path

from tools.recovery import backup, postgres
from tools.recovery.media import name
from tools.recovery.restore import Recovery
from workbench.resources.protection import summary


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action",
        choices=(
            "daily",
            "snapshot",
            "copy",
            "abandon",
            "audit",
            "verify",
            "restore",
            "exercise",
            "retire",
            "status",
            "inspect",
            "settle",
            "observe",
            "witness",
            "accept",
            "reconcile",
        ),
    )
    parser.add_argument("--config", type=Path)
    parser.add_argument("--evidence", type=Path)
    parser.add_argument("--slot", choices=("active", "rollback", "restarted"))
    parser.add_argument("--values", type=Path)
    parser.add_argument("--pods", type=Path)
    parser.add_argument("--config-dir", type=Path, action="append", default=[])
    parser.add_argument("--receipt")
    parser.add_argument("--approver")
    parser.add_argument("--point")
    parser.add_argument("--scope", choices=("data", "site", "daily"), default="site")
    parser.add_argument("--sha256")
    parser.add_argument("--project")
    parser.add_argument("--version")
    parser.add_argument("--survivor", choices=("nvme", "hdd"))
    args = parser.parse_args()
    action = args.action
    if action == "observe":
        from tools.recovery.acceptance import observe

        if not args.evidence or not args.slot or not args.values or not args.pods:
            parser.error("observe requires evidence, slot, Helm values and Pod list")
        return observe(
            args.evidence,
            args.slot,
            json.loads(args.values.read_bytes()),
            json.loads(args.pods.read_bytes()),
            config_dirs=args.config_dir,
        )
    if not args.config:
        parser.error("expected --config")
    config = json.loads(args.config.read_bytes())
    point = args.point
    expected = args.sha256
    if action == "settle":
        from tools.recovery.inspection import settle

        if not args.project or not args.version or not args.sha256:
            parser.error("settle requires project, version and the registered digest")
        return settle(config, name(args.project), name(args.version), args.sha256)
    if action == "inspect":
        from tools.recovery.inspection import inspect

        return inspect(config)
    if action == "status":
        if not args.project:
            parser.error("status requires --project")
        with postgres.connect() as db:
            return summary(db, name(args.project))
    if not point:
        parser.error("expected --point")
    name(point)
    if args.survivor and action not in ("verify", "restore", "reconcile"):
        parser.error("single-medium mode is limited to inventory or isolated partial restore")
    if action in ("snapshot", "daily"):
        result = backup.snapshot(config, point, args.scope if action == "snapshot" else "daily")
        if action == "snapshot":
            return result
    if action in ("copy", "daily"):
        return backup.copy(config, point)
    if action == "abandon":
        return backup.abandon(config, point)
    if not expected:
        parser.error("expected the independently recorded --sha256")
    if action == "witness":
        from tools.recovery.acceptance import witness

        if not args.evidence or not args.project:
            parser.error("witness requires evidence and project")
        return witness(config, point, expected, args.evidence, name(args.project))
    if action == "accept":
        from tools.recovery.acceptance import accept

        if not args.evidence or not args.receipt or not args.approver:
            parser.error("accept requires evidence, witness receipt and reviewing owner")
        return accept(config, point, expected, args.evidence, args.receipt, args.approver)
    if action == "verify":
        return backup.verify(config, point, expected, survivor=args.survivor)
    if action == "audit":
        return backup.audit(config, point, expected)
    if action == "retire":
        return backup.retire(config, point, expected)
    if action == "reconcile":
        from tools.recovery.reconcile import reconcile

        if not args.project or not args.version:
            parser.error("reconciliation requires --project and --version")
        return reconcile(
            config, point, expected, name(args.project), name(args.version), survivor=args.survivor
        )
    target = Recovery(config, point, expected, survivor=args.survivor)
    if action == "restore":
        return target.restore()
    return target.exercise()


if __name__ == "__main__":
    try:
        print(json.dumps(main(), sort_keys=True, ensure_ascii=False))
    except Exception as exc:
        report = dict(error=type(exc).__name__, issue=backup.issue(exc))
        if type(exc) in (ValueError, RuntimeError):
            report["detail"] = str(exc)[:160]
        print(json.dumps(report), file=sys.stderr)
        raise SystemExit(1) from None
