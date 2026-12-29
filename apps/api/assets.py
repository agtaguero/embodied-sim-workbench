"""Routes for the authenticated resource and model libraries."""

from typing import Annotated

from fastapi import Query

from contracts import Id, Sha256, Version
from contracts.api import Inventory
from contracts.api.assets import Annotation, Decision, Kind, Registration
from workbench.resources import assets


def mount(router, registry, site, Auth, wire):
    @router.get("/assets")
    def listing(
        project: Id,
        kind: Kind,
        auth: Auth,
        q: Annotated[str, Query(max_length=128)] = "",
        after: Id | None = None,
        limit: Annotated[int, Query(ge=1, le=50)] = 15,
        show_hidden: bool = False,
    ):
        return assets.listing(registry, project, auth(), kind, q, after, limit, show_hidden)

    @router.get("/assets/catalog")
    def catalog(
        project: Id,
        kind: Kind,
        auth: Auth,
        q: Annotated[str, Query(max_length=128)] = "",
        page: Annotated[int, Query(ge=0)] = 0,
        limit: Annotated[int, Query(ge=1, le=50)] = 15,
    ):
        return assets.catalog(registry, project, auth(), kind, q, page, limit)

    @router.put("/assets/{version}/external")
    def register(
        project: Id, version: Id, body: Annotated[Registration, wire(Registration)], auth: Auth
    ) -> Inventory:
        return registry.register(
            project, auth, version, body.external, protect=body.private, kind=body.kind
        )

    @router.get("/assets/{version}/detail")
    def detail(project: Id, version: Id, sha256: Sha256, auth: Auth):
        return assets.detail(registry, project, auth(), site, version, sha256)

    @router.put("/assets/source")
    def declare(project: Id, body: Annotated[Annotation, wire(Annotation)], auth: Auth) -> Version:
        return assets.declare(registry, project, auth(), body)

    @router.post("/assets/{version}/check")
    def check(project: Id, version: Id, sha256: Sha256, auth: Auth):
        return assets.check(registry, project, auth, version, sha256)

    @router.post("/assets/decisions")
    def decide(project: Id, body: Annotated[Decision, wire(Decision)], auth: Auth) -> Version:
        return assets.decide(registry, project, auth(), site, body)
