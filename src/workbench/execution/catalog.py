"""List native options against the same binding and versions used for submission."""

from contracts.api.evaluation import Choice
from workbench.access import Conflict, Denied, member
from workbench.benchmarks import evaluation, production
from workbench.execution import runs


def _access(db, project, actor, binding):
    reason = None
    try:
        member(db, project, actor, "write")
    except Denied:
        member(db, project, actor)
        reason = "你在此项目中只有查看权限，提交任务需要编辑权限"
    except Conflict:
        reason = "站点正在维护，暂不能提交任务"
    if not db.execute(
        "SELECT 1 FROM active_bindings WHERE project=%s AND template=%s FOR SHARE",
        (project, binding),
    ).fetchone():
        return None, "当前配置未启用，请确认站点绑定后刷新"
    return binding, reason


def _unavailable(db, project, requests):
    # Every case in a profile shares version pins. Use the submission path
    # without loading scene inventories or individual material files.
    dependencies = {
        digest: {(ref.version_id, ref.sha256, kind) for ref, kind in runs.inputs(request)}
        for digest, request in requests
    }
    if not dependencies:
        return {}
    ids = {key for refs in dependencies.values() for key, _, _ in refs}
    ready = {
        (row["id"], row["sha256"], row["kind"])
        for row in db.execute(
            """SELECT id,sha256,kind FROM versions WHERE project=%s AND id=ANY(%s)
               AND state='ready' AND available""",
            (project, sorted(ids)),
        )
    }
    return {
        digest: {"权重" if kind == "weights" else "配套材料" for _, _, kind in refs - ready}
        for digest, refs in dependencies.items()
        if not refs <= ready
    }


def _profiles(site):
    for profile in site.evaluations:
        case = profile.program.scenarios[0]
        choice = Choice(group=case.group, task=case.task, seed=case.seed, count=1)
        yield profile.digest(), profile.request(choice)


def benchmarks(db, project, actor, site):
    """Submission rechecks every pin under lock even after this preview."""
    if not site or site.inputs.project != project:
        member(db, project, actor)
        return evaluation.catalog(None)
    result = evaluation.catalog(site)
    result["binding"], blocked = _access(db, project, actor, result["binding"])
    missing = {} if blocked else _unavailable(db, project, _profiles(site))
    if not blocked and not missing:
        return result
    for benchmark in result["benchmarks"]:
        disabled = []
        for program in benchmark["programs"]:
            profiles = program["profiles"]
            program["profiles"] = []
            for profile in profiles:
                digest = profile["digest"]
                if blocked or digest in missing:
                    disabled.append(digest)
                else:
                    program["profiles"].append(profile)
        if disabled:
            reason = blocked
            if not reason:
                names = "、".join(sorted({name for d in disabled for name in missing[d]}))
                reason = f"{len(disabled)} 套配置缺少可用的{names}版本，请重新核验"
            benchmark["reason"] = "。".join(filter(None, (benchmark["reason"], reason)))
    return result


def demonstrations(db, project, actor, site):
    if not site or site.inputs.project != project:
        member(db, project, actor)
        return production.catalog(None)
    _, blocked = _access(db, project, actor, site.digest())
    requests = ((item.digest(), item.request) for item in site.production)
    missing = {} if blocked else _unavailable(db, project, requests)
    result = production.catalog(site)
    for row in result:
        if row["digest"] and (blocked or row["digest"] in missing):
            row.update(
                recipe=None, digest=None, reason=blocked or "缺少可用的配套材料版本，请重新核验"
            )
    return result
