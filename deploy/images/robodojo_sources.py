"""Stage pinned GitHub archives offline, without installing or launching Isaac Sim.

Supply the codeload tar.gz of each repository/revision below under its short
archive name. The matching wheels for Python 3.11 on Linux x86_64 are pinned in
robodojo.lock. To reproduce its two sdist builds, use the source digests in
robodojo-sources.sha256, SOURCE_DATE_EPOCH=1735689600, PYTHONHASHSEED=0 and
pip wheel --no-deps --no-index --no-cache-dir --no-build-isolation.

Use a private copy of the selected Assets. With that copy at /materials/Assets,
run the staged utils/update_embodiment_config_path.py from /materials to generate
the cuRobo configs there. Remount the prepared copy read-only at the same path.
Add the staged root, XPolicyLab, third_party/curobo and the IsaacLab source
package roots to PYTHONPATH in the role. No license decision is made here.
"""

import argparse
import hashlib
import shutil
import tarfile
import tempfile
from pathlib import Path

# Keep only the upstream runtime trees, including licenses and package metadata.
SOURCES = {
    "dojo.tgz": (
        "RoboDojo-Benchmark/RoboDojo",
        "90cdf710580e4fa6585961dbec0fdb881050fd2b",
        ".",
        ("env/", "env_cfg/", "src/", "task/", "utils/", "README", "LICENSE"),
    ),
    "dojo-lab.tgz": (
        "yuechen0614/IsaacLab",
        "afca7b09d60d8beb9c1cb28b43066499940b969b",
        "third_party/IsaacLab",
        ("source/", "apps/", "VERSION", "LICENSE", "CONTRIBUTORS"),
    ),
    "dojo-cu.tgz": (
        "yuechen0614/curobo",
        "d17b54ce32cba095c0b000c4c58777075d11de0e",
        "third_party/curobo",
        ("curobo/", "setup.py", "pyproject.toml", "LICENSE", "README"),
    ),
    "xpolicy.tgz": (
        "XPolicyLab/XPolicyLab",
        "ef2cc0de8604a901b9491cf166bb9e1f26d72e0b",
        "XPolicyLab",
        (
            "policy/Pi_05/",
            "policy/demo_policy/",
            "utils/",
            "client_server/",
            "model_template.py",
            "setup_policy_server.py",
            "__init__.py",
            "LICENSE",
        ),
    ),
}


def stage(archives: Path, destination: Path):
    lock = Path(__file__).with_name("robodojo-sources.sha256")
    hashes = {n: h for h, n in map(str.split, lock.read_text().splitlines())}
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(destination)
    with tempfile.TemporaryDirectory(dir=destination.parent) as work:
        tree = Path(work) / "source"
        for name, (repo, commit, target, prefixes) in SOURCES.items():
            header = repo.split("/")[1] + "-" + commit
            with (archives / name).open("rb") as source:
                if hashlib.file_digest(source, "sha256").hexdigest() != hashes[name]:
                    raise ValueError(f"wrong source digest for {name}")
                source.seek(0)
                with tarfile.open(fileobj=source, mode="r:gz") as archive:
                    for item in archive:
                        if item.isdir():
                            continue
                        base, _, member = item.name.partition("/")
                        if base != header or ".." in Path(member).parts or member.startswith("/"):
                            raise ValueError(f"unexpected member in {name}: {item.name}")
                        if not member.startswith(prefixes):
                            continue
                        if not item.isfile():
                            raise ValueError(f"unexpected link in {name}: {member}")
                        out = tree / target / member
                        out.parent.mkdir(parents=True, exist_ok=True)
                        with archive.extractfile(item) as data, out.open("xb") as file:
                            shutil.copyfileobj(data, file)
                        if item.mode & 0o111:
                            out.chmod(0o755)
        (tree / "Assets").symlink_to("/materials/Assets")
        tree.rename(destination)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archives", type=Path)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    stage(args.archives, args.destination)
