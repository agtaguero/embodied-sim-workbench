"""Restore the two missing MDL entry points in RoboDojo 72891601 layouts."""

import json
import os
from contextlib import ExitStack, contextmanager
from hashlib import sha256
from pathlib import Path

from workers.common.session import event

# 90cdf710 takes the filename stem as a material name. In these two
# modules the generic material has a different name. Never select a
# patterned or coloured variant by directory order.
BASES = {
    "material_0291": (
        "Rug_Carpet.mdl",
        "Rug_Carpet_Base",
        "be74aa665074802f2a0d71ae0bfa7e9f113ee6c1e09e3f2425a32f1ed8a2992f",
    ),
    "material_0508": (
        "Caoutchouc.mdl",
        "Rubber",
        "005928e154aa9328a0019dc15c38814aa36872db1d67a922389b2593abb37cdb",
    ),
}


def selections(scene):
    return {
        "table": scene.get("Table", {}).get("default"),
        "ground": scene.get("Ground", {}).get("materials", {}).get("default"),
    }


def _creator(create, path, entry):
    def bind(filename, name, target):
        if Path(filename).resolve() != path or name != path.stem:
            raise ValueError("unexpected RoboDojo MDL selection")
        return create(filename, entry, target)

    return bind


def _shader(env, kind):
    import omni.usd
    from pxr import UsdShade

    manager = env.scene_manager
    if kind == "table":
        obj = manager._tables[0]
    else:
        (obj,) = manager._grounds[0]
    prim = omni.usd.get_context().get_stage().GetPrimAtPath(obj.prim_path)
    material, _ = UsdShade.MaterialBindingAPI(prim).ComputeBoundMaterial()
    return UsdShade.Shader(omni.usd.get_shader_from_material(material.GetPrim(), get_prim=True))


@contextmanager
def bind_materials(env, layout):
    """Restrict the adapter to this reset in the single-environment Kit child."""
    choices = selections(json.loads(layout.read_bytes()))
    fixes = {k: v for k, v in choices.items() if v in BASES}
    if not fixes:
        yield
        return

    from env.scene_manager.objects import ground, table

    root = Path(os.environ.get("ROBODOJO_MATERIALS", "/materials")) / "Assets/Material"
    expected = {}
    with ExitStack() as restore:
        for kind, folder in fixes.items():
            filename, entry, checksum = BASES[folder]
            path = root / folder / filename
            if path.resolve() != path or sha256(path.read_bytes()).hexdigest() != checksum:
                raise ValueError("different RoboDojo MDL module")
            module = table if kind == "table" else ground
            create = module.create_mdl_material
            restore.callback(setattr, module, "create_mdl_material", create)
            module.create_mdl_material = _creator(create, path, entry)
            expected[kind] = (path, entry, checksum)
        yield

    # Ground can swallow a creation failure and bind a flat colour instead.
    # Inspect the effective material before exposing even the first frame.
    for kind, (path, entry, checksum) in expected.items():
        shader = _shader(env, kind)
        source = shader.GetSourceAsset("mdl")
        if (
            not source
            or Path(source.resolvedPath or source.path).resolve() != path
            or shader.GetSourceAssetSubIdentifier("mdl") != entry
        ):
            raise ValueError("incorrect RoboDojo MDL binding")
        event("mdl-binding", surface=kind, material=entry, sha256=checksum)
