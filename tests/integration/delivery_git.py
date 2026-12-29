"""Run with pytest in the offline operations image, which includes Git."""

import json
import subprocess
import sys

import pytest

from tools.delivery.automatic import head, repository
from tools.delivery.build import export
from tools.delivery.records import Records
from workbench.storage.capacity import identity


def test_export_uses_only_the_named_commit_and_the_approved_repository(tmp_path, monkeypatch):
    def git(*args):
        return subprocess.check_output(["git", *args]).decode().strip()

    monkeypatch.setenv("HOME", str(tmp_path))
    checkout = tmp_path / "checkout"
    mirror = tmp_path / "mirror"
    git("init", "-q", "-b", "main", str(checkout))
    monkeypatch.chdir(checkout)
    with pytest.raises(ValueError, match="bare"):
        repository()
    (checkout / "apps").mkdir()
    (checkout / "deploy").mkdir()
    (checkout / "deploy/recipe").write_text("recipe")
    source = checkout / "apps/main.py"
    revisions = []
    for value in ("reviewed", "replaced"):
        source.write_text(value)
        git("add", "apps", "deploy")
        git("-c", "user.email=t@example.org", "-c", "user.name=t", "commit", "-qm", value)
        revisions.append(head())
    git("clone", "--bare", "-q", str(checkout), str(mirror))
    git("replace", *revisions)
    source.write_text("local only")
    monkeypatch.chdir(checkout / "apps")
    monkeypatch.setenv("GIT_DIR", str(tmp_path / "missing"))
    monkeypatch.delenv("GIT_NO_REPLACE_OBJECTS", raising=False)
    output = tmp_path / "manual"
    export(revisions[0], output)
    assert (output / "apps/main.py").read_text() == "reviewed"
    assert (output / "deploy/recipe").read_text() == "recipe"
    with pytest.raises(FileExistsError):
        export(revisions[1], output)
    monkeypatch.chdir(mirror)
    assert repository() == identity(mirror)
    assert head() == revisions[1]
    export(head(), tmp_path / "automatic")
    assert (tmp_path / "automatic/apps/main.py").read_text() == "replaced"


def test_duplicate_cli_trigger_yields_to_the_other_process(tmp_path):
    records = Records(tmp_path / "records")
    records.initialize()
    config = tmp_path / "site.json"
    config.write_text(
        json.dumps(
            dict(
                records=str(records.root),
                registry={},
                work=str(tmp_path),
                capacity=dict(root=str(tmp_path), volumes={}),
            )
        )
    )
    original = records.pointer.read_bytes()
    with records.invocation() as owned:
        assert owned
        result = subprocess.check_output([sys.executable, "-m", "tools.delivery", config, "auto"])
    assert json.loads(result) == {"status": "busy"}
    assert records.pointer.read_bytes() == original
