from uuid import uuid4

import pytest

from contracts.api.trial import Trial
from tools.evaluation import register
from workbench.access import Conflict, Denied


def test_register_checks_identity_and_leaves_activation_to_release(
    site, enabled, staged_evaluation
):
    install, catalog, _ = staged_evaluation
    profile = install(enabled)
    candidate = Trial.model_validate_json(
        enabled.model_copy(update={"packaged": True, "evaluations": (profile,)}).canonical_bytes()
    )
    with site.db.session() as conn:
        active = conn.execute(
            "SELECT template FROM active_bindings WHERE project=%s", (site.project,)
        ).fetchone()["template"]
        origin = conn.execute("SELECT origin::text FROM recovery_state").fetchone()["origin"]
    args = dict(owner="alice", origin=origin, active=active)

    def do(**overrides):
        return register(site.db, candidate, catalog, **(args | overrides))

    with pytest.raises(Denied):
        do(owner="carol")
    with pytest.raises(Conflict):
        do(origin=str(uuid4()))
    with pytest.raises(Conflict):
        do(active=candidate.digest())
    first = next(iter(catalog))
    with pytest.raises(ValueError, match="catalogue differs"):
        register(
            site.db, candidate, {**catalog, first: {**catalog[first], "project": "other"}}, **args
        )
    with site.db.session() as conn:
        assert not conn.execute(
            "SELECT id FROM versions WHERE project=%s AND id LIKE 'eval-%%'", (site.project,)
        ).fetchall()
    assert do() == do() == 6
    with site.db.session() as conn:
        assert (
            conn.execute(
                "SELECT template FROM active_bindings WHERE project=%s", (site.project,)
            ).fetchone()["template"]
            == active
        )
        assert (
            len(
                conn.execute(
                    "SELECT id FROM versions WHERE project=%s AND id LIKE 'eval-%%' AND state='ready'",
                    (site.project,),
                ).fetchall()
            )
            == 6
        )
