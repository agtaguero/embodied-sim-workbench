"""Verify RoboDojo 90cdf710's visual override before the first policy request."""

import json
import os
import re
from hashlib import sha256
from pathlib import Path

FOLD = {"fold_clothes": "train", "fold_clothes_random": "test"}
GARMENTS = "Assets/Object/RoboDojo/Garment/Top_Long"


def selection(layout, task):
    """Use the saved selection, never resample the material folder."""
    (garment,) = json.loads(layout.read_bytes())["Garment"]["Top_Long"]
    visual = garment["visual"]
    prefix = f"$Robodojo_ASSETS/Material/Garment/{FOLD[task]}/"
    usd = visual["visual_usd_path"]
    if (
        garment["physics"]["type"] != "garment"
        or visual.get("color") is not None
        or visual.get("visible") is not True
        or not re.fullmatch(re.escape(prefix) + r"[A-Za-z0-9]+_1K_JPG\.usd", usd)
    ):
        raise ValueError("unexpected Top_Long material selection")
    return (
        f"{GARMENTS}/{garment['category_idx']:05d}/object.usdz",
        usd.replace("$Robodojo_ASSETS/", "Assets/", 1),
    )


def _sourced(prim, path):
    return (
        path.is_file()
        and path.resolve() == path
        and any(
            Path(spec.layer.realPath).resolve() == path
            for spec in prim.GetPrimStack()
            if spec.layer.realPath
        )
    )


def check_binding(mesh, package, visual):
    """Read composed full and preview bindings, including the garment's face subsets."""
    from pxr import UsdGeom, UsdShade

    if not mesh or not mesh.IsA(UsdGeom.Mesh) or not _sourced(mesh, package):
        raise ValueError("wrong garment geometry source")
    api = UsdShade.MaterialBindingAPI
    material, _ = api(mesh).ComputeBoundMaterial()
    if (
        not material
        or material.GetPrim().GetName() != visual.stem
        or not _sourced(material.GetPrim(), visual)
    ):
        raise ValueError("wrong garment visual source")

    subsets = [p for p in mesh.GetChildren() if p.IsA(UsdGeom.Subset)]
    for p in [mesh, *subsets]:
        for purpose in (UsdShade.Tokens.allPurpose, UsdShade.Tokens.full, UsdShade.Tokens.preview):
            bound, rel = api(p).ComputeBoundMaterial(purpose)
            if (
                not bound
                or bound.GetPath() != material.GetPath()
                or not rel
                or rel.GetPrim() != mesh
                or api.GetMaterialBindingStrength(rel) != UsdShade.Tokens.strongerThanDescendants
            ):
                raise ValueError("garment material override not effective")

    shader = material.ComputeSurfaceSource()[0]
    if (
        not shader
        or shader.GetIdAttr().Get() != "UsdPreviewSurface"
        or not _sourced(shader.GetPrim(), visual)
    ):
        raise ValueError("unexpected garment surface shader")
    textures = {}
    folder = visual.with_name(visual.stem.replace("_1K_JPG", "_1K-JPG"))
    for name, filename, output in (
        ("diffuseColor", "BaseColor.jpg", "rgb"),
        ("roughness", "Roughness.jpg", "r"),
    ):
        links = shader.GetInput(name).GetAttr().GetConnections()
        if (
            len(links) != 1
            or not links[0].HasPrefix(material.GetPath())
            or links[0].name != "outputs:" + output
        ):
            raise ValueError("disconnected garment texture")
        node = UsdShade.Shader(mesh.GetStage().GetPrimAtPath(links[0].GetPrimPath()))
        if (
            not node
            or node.GetIdAttr().Get() != "UsdUVTexture"
            or not _sourced(node.GetPrim(), visual)
        ):
            raise ValueError("unexpected garment texture shader")
        asset = node.GetInput("file").Get()
        path = folder / filename
        if (
            not asset
            or not asset.resolvedPath
            or Path(asset.resolvedPath).resolve() != path
            or not path.is_file()
            or path.resolve() != path
        ):
            raise ValueError("wrong or unresolved garment texture")
        textures[filename] = sha256(path.read_bytes()).hexdigest()
    return dict(material=visual.name, subsets=len(subsets), textures=textures)


def validate_garment(env, case, layout, root=None):
    """Call immediately after _reset with the verified layout from _checked_layout."""
    if case["task"] not in FOLD:
        return None
    if root is None:
        root = Path(os.environ.get("ROBODOJO_MATERIALS", "/materials"))
    if layout.name != f"{case['task']}_{case['index']}.json" or layout.parent.name != str(
        case["seed"]
    ):
        raise ValueError("wrong garment layout")
    package, visual = selection(layout, case["task"])
    (garment,) = env.scene_manager.get_objects(env_ids=[0], object_type="garment").values()
    mesh = garment.stage.GetPrimAtPath(garment.mesh_prim_path)
    return check_binding(mesh, root / package, root / visual)
