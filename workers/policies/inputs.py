"""Verify a sealed policy checkpoint and prepare the role's private OpenPI cache."""

import os
import shutil
from pathlib import Path


def checkpoint(root: Path, relative: str, weights: str) -> Path:
    """Measure names relative to the benchmark root, including the step prefix."""
    from contracts.api import Manifest
    from contracts.artifacts import Member

    path = root if relative == "." else root / Member.relative_name(relative)
    if path.resolve() != path.absolute():
        raise ValueError("symlink in checkpoint root")
    names = []
    for entry in path.rglob("*"):
        if entry.is_symlink():
            raise ValueError("symlink in checkpoint")
        if not entry.is_dir():
            names.append(str(entry.relative_to(root)))
    if not names:
        raise ValueError("missing policy checkpoint")
    manifest = Manifest(members=tuple(Member.measure(root, n) for n in sorted(names)))
    if manifest.digest() != weights:
        raise ValueError("checkpoint differs from the selected policy weights")
    return path


def tokenizer(root: Path) -> None:
    """Copy the prepared tokenizer before OpenPI attempts its first lookup."""
    source = root / "tokenizer/paligemma_tokenizer.model"
    if source.resolve() != source.absolute() or not source.is_file():
        raise ValueError("missing or indirect tokenizer")
    cache = Path(os.environ["OPENPI_DATA_HOME"]) / "big_vision"
    cache.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, cache / source.name)
