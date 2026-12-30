"""Offline CPU check for 150 planned RoboDojo garment bindings.

Pass the unmodified material root and a separate overlay with six converted USDZs.
Run with Python 3.11, usd-core 25.5.1 and the project on PYTHONPATH.
"""

import json
import sys
from contextlib import contextmanager
from pathlib import Path

from pxr import Sdf, Usd, UsdGeom, UsdShade

from tools.robodojo_assets import (
    DERIVED,
    GARMENTS,
    LOCAL,
    MDL_FILES,
    ORIGINAL,
    SOURCES,
    STAND,
    detach,
    digest,
    localize,
    require,
    validate_package,
)
from workers.benchmarks.garment_check import FOLD, check_binding, selection
from workers.benchmarks.robodojo import LAYOUT_ROOT, verify_layouts
from workers.common.session import canonical
from workers.common.session import digest as sha

# Canonical relative path -> SHA-256 for the 42 selected USDs and 84 active textures.
MATERIALS = "02868b9d6db8ae876dc716310400b69c44dd8a0379dc27118d67d97d9ec6a079"


def check_layers(root, overlay):
    original = root / STAND / "object.usd"
    stand = overlay / STAND / "object.usd"
    for path, expected in ((original, ORIGINAL), (stand, LOCAL)):
        require(path.resolve() == path and digest(path) == expected, "wrong camera stand")
    for name, expected in MDL_FILES.items():
        path = stand.parent / "Base" / name
        require(path.resolve() == path and digest(path) == expected, "wrong local MDL file")
    expected_stand = Sdf.Layer.CreateAnonymous("expected.usda")
    expected_stand.TransferContent(Sdf.Layer.FindOrOpen(str(original)))
    localize(expected_stand)
    require(
        expected_stand.ExportToString() == Sdf.Layer.FindOrOpen(str(stand)).ExportToString(),
        "unexpected stand edits",
    )
    for key, (expected, texture, count) in SOURCES.items():
        rel = f"{GARMENTS}/{key}/object.usdz"
        for path, checksum in ((root / rel, expected), (overlay / rel, DERIVED[key])):
            require(path.resolve() == path and digest(path) == checksum, "wrong package " + rel)
        layer = Sdf.Layer.CreateAnonymous("expected.usd")
        layer.TransferContent(Sdf.Layer.FindOrOpen(str(root / rel)))
        detach(layer, texture, count)
        derived = validate_package(overlay / rel)
        require(layer.ExportToString() == derived.ExportToString(), "unexpected garment edits")


@contextmanager
def rejected(reason):
    try:
        yield
    except ValueError as error:
        if reason not in str(error):
            raise
    else:
        raise AssertionError("accepted invalid binding: " + reason)


def compose(package, visual, *, faults=False):
    # GarmentObject._apply_visual_material references the saved material and binds
    # the first child to the first Mesh with strongerThanDescendants.
    stage = Usd.Stage.CreateInMemory()
    prim = stage.DefinePrim("/Garment")
    require(prim.GetReferences().AddReference(str(package)), "invalid garment reference")
    (mesh,) = [p for p in Usd.PrimRange(prim) if p.IsA(UsdGeom.Mesh)]
    look = stage.DefinePrim("/Garment/Looks/visual_material")
    require(look.GetReferences().AddReference(str(visual)), "invalid visual reference")
    (child,) = look.GetChildren()
    binding = UsdShade.MaterialBindingAPI(mesh)
    material = UsdShade.Material(child)
    if faults:
        with rejected("visual source"):
            check_binding(mesh, package, visual)
        require(binding.Bind(material, UsdShade.Tokens.weakerThanDescendants), "test bind failed")
        with rejected("override not effective"):
            check_binding(mesh, package, visual)
    require(
        binding.Bind(material, UsdShade.Tokens.strongerThanDescendants), "garment binding failed"
    )
    result = check_binding(mesh, package, visual)
    if faults:
        # Inject a valid but wrong texture into the in-memory stage only.
        shader = material.ComputeSurfaceSource()[0]
        color = shader.GetInput("diffuseColor").GetAttr().GetConnections()[0]
        asset = stage.GetPrimAtPath(color.GetPrimPath()).GetAttribute("inputs:file")
        wrong = Path(asset.Get().resolvedPath).with_name("Roughness.jpg")
        require(wrong.is_file() and asset.Set(Sdf.AssetPath(str(wrong))), "fault setup failed")
        with rejected("wrong or unresolved"):
            check_binding(mesh, package, visual)
    return result


def verify(root, overlay):
    verify_layouts(root)
    check_layers(root, overlay)
    selected = {}
    total = 0
    subsets = 0
    for task in FOLD:
        for seed in range(3):
            for index in range(25):
                layout = root / LAYOUT_ROOT / str(seed) / f"{task}_{index}.json"
                name, material = selection(layout, task)
                visual = root / material
                before = compose(root / name, visual)
                after = compose(overlay / name, visual, faults=seed == index == 0)
                require(before == after, "changed garment material for " + layout.name)
                selected[material] = digest(visual)
                for file, value in before["textures"].items():
                    selected[material.replace("_1K_JPG.usd", "_1K-JPG/") + file] = value
                total += 1
                subsets += before["subsets"]
    require(sha(canonical(selected)) == MATERIALS, "unexpected garment material contents")
    return dict(layouts=total, subsets=subsets, material_files=len(selected), sha256=MATERIALS)


if __name__ == "__main__":
    print(json.dumps(verify(Path(sys.argv[1]), Path(sys.argv[2]))))
