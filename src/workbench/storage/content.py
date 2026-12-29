"""Physical access to trusted, read-only directory entries and verified byte streams."""

import json
from collections.abc import Mapping
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import Literal, Self

from pydantic import model_validator

from contracts import Contract, Text
from contracts.api import External, Manifest, Upload
from contracts.artifacts import Member

BLOCK = 1024 * 1024


class ObjectLocation(Contract):
    """Non-secret physical storage binding of the target, separate from logical keys."""

    stage: Text
    final: Text
    prefix: str

    @model_validator(mode="after")
    def valid(self) -> Self:
        if self.stage == self.final or any(
            "/" in b or b.strip() != b for b in (self.stage, self.final)
        ):
            raise ValueError("expected separate staging and final buckets")
        if self.prefix:
            Member.relative_name(self.prefix)
        return self

    @classmethod
    def from_site(cls, settings):
        return cls(
            stage=settings["stage"], final=settings["final"], prefix=settings.get("prefix", "")
        )


class BoundCatalog(Contract):
    format: Literal["workbench-catalog/1"]
    objects: ObjectLocation
    entries: dict[str, dict]


def read_catalog(path):
    """Legacy files are bare entry maps. Never guess defaults for a versioned catalog."""
    value = json.loads(path.read_bytes())
    if not isinstance(value, dict):
        raise ValueError("invalid catalog")
    if all(isinstance(row, dict) and "asset" in row for row in value.values()):
        return value, None
    bound = BoundCatalog.model_validate(value)
    return bound.entries, bound.objects


class Mismatch(Exception):
    """A missing or different object must never be substituted by name."""


def verify(stream, member: Member, output=None):
    checksum = sha256()
    length = 0
    while block := stream.read(BLOCK):
        length += len(block)
        if length > member.size:
            raise Mismatch
        checksum.update(block)
        if output is not None:
            output.write(block)
    if length != member.size or checksum.hexdigest() != member.sha256:
        raise Mismatch


@dataclass(frozen=True)
class Entry:
    root: Path
    asset: Upload

    def read(self, member: Member, output=None):
        # The catalog and the entire mounted tree are immutable to requesters.
        path = self.root
        try:
            for component in Path(member.path).parts:
                path /= component
                if path.is_symlink():
                    raise Mismatch
            if not path.is_file():
                raise Mismatch
            with path.open("rb") as stream:
                verify(stream, member, output)
        except OSError as exc:
            raise Mismatch from exc

    def check(self, manifest: Manifest):
        if manifest != self.asset.manifest:
            raise Mismatch
        for item in manifest.members:
            self.read(item)


Catalog = Mapping[tuple[str, str, str], Entry]


def locate(catalog: Catalog, project: str, external: External) -> Entry:
    try:
        return catalog[project, external.library, external.entry]
    except KeyError as exc:
        raise Mismatch from exc
