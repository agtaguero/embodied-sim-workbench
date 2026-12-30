"""Build only the seven RoboDojo 72891601 derivatives and nine local MDL dependencies.

Offline, Python 3.11 with usd-core 25.5.1. Never write to the originals.
Only for 90cdf710 with the per-layout garment check and the explicit fallback
for the unavailable steel-plate normal. See tests/e2e/robodojo_assets.py.
"""

import argparse
import json
import os
import time
import zipfile
from hashlib import sha256
from importlib.metadata import version
from pathlib import Path
from tempfile import TemporaryDirectory

from workers.benchmarks.garment_check import GARMENTS

# Pinned Top_Long ID -> (source hash, texture number, material count).
SOURCES = {
    "00001": ("68df646ef639de2ef9ec4b8a7483d8ec03cec8858578e5d4665b8d116bd3a063", "015", 1),
    "00004": ("023ff9a35ce6f458f62936343a034f1556222e0ea8c5dbe15892858ad1a39cbc", "073", 2),
    "00006": ("e3de81f612e5467990c2511c377a3c4eb02358b60b8fb54dac917ba7e23339b6", "010", 1),
    "00007": ("2c3ab7d849b315f936ac40500f16675342210a2a2176bf2c6feda748efe9ebdb", "033", 2),
    "00009": ("4aaa99e37742c850bec40de1a32b42c49dce41903d728a6e44398fc640e483b7", "034", 2),
    "00011": ("9663338a36113b404b414761776a296a876860f51bd917ab840b40f761d22b0c", "015", 1),
}
DERIVED = {
    "00001": "e07c319ab5d22c2d4449543b8cb021ba5dc532227182bbf5174a6649150e6844",
    "00004": "b9c7e19052507d8dad8129d3bae06bf99dc650411919046e17aff28d025f5318",
    "00006": "f7d0c3c9b0a873dafca8774a0249fd91ded69e5564689b77e1ecb060ba0dc24e",
    "00007": "6fe8a67f357d5c2fd11e0459979865083d7fbf9b6998bb852f0a89356a6c3d2a",
    "00009": "3812255a7f7a445b20315da8a881f09efd697cefcb0cc9ce43939f2b7fbf736f",
    "00011": "e07c319ab5d22c2d4449543b8cb021ba5dc532227182bbf5174a6649150e6844",
}
STAND = "Assets/Object/RoboDojo/Geometry/camera_stand/00000"
ORIGINAL = "6c4b9ec4cd325f6e47d862b87e7dddbe9adc5e9a5aa0f04224c47d0f16a600a8"
LOCAL = "6d9b5075d5f5740314e6a49f11966219ad79be511e205cdc291464d3e613e944"
BASE = "https://omniverse-content-production.s3.us-west-2.amazonaws.com/Materials/2023_1/Base/"
MDL_FILES = {
    "Metals/Aluminum_Anodized.mdl": "5469bfef01fbd8c4b1784ed90884a29d93eb68ce6f27a8ae61803411ea3fb713",
    "Metals/Aluminum_Anodized/Aluminum_Anodized_BaseColor.png": "d1d042502d7d94bca13cee10c63ab5b3801fb0a46e26d79169e13f5b9c7b5a31",
    "Metals/Aluminum_Anodized/Aluminum_Anodized_Normal.png": "6dc1cb1b23a9abd766188a85ccbad1a2639d0a9a334f284e359c6c5d4438608e",
    "Metals/Aluminum_Anodized/Aluminum_Anodized_ORM.png": "768f2dbb4f702a9624b912b431efd1a6a8e0ff3e93744cf54f3866ef8f7986e9",
    "Metals/Aluminum_Cast.mdl": "78c3edb2398c7a48618ebe011a9a9d09802e56e1af041ea7797b115f934bce53",
    "Metals/Aluminum_Cast/Aluminum_Cast_BaseColor.png": "03ab7494d37e1f6551a26894628c5fe03a65b4d85a09ed11337e184852a580b3",
    "Metals/Aluminum_Cast/Aluminum_Cast_N.png": "812c0161ea14abc581cb35c47b33dc6005c089f8e82dca6cb4dd4832deb0556c",
    "Metals/Aluminum_Cast/Aluminum_Cast_ORM.png": "571eba5a99da444b681609a722a29914490c6dae45d230dac471a45875211a4c",
    "Plastics/Plastic_ABS.mdl": "996caa235e62010e15fcf8c820ffdf502a3c276fc416d3f95298e325adf44616",
}
WIRES = (
    ("Image_Texture", "diffuse", "rgb", "diffuseColor"),
    ("Image_Texture_001", "diffuse", "a", "opacity"),
    ("Image_Texture_002", "normal", "rgb", "normal"),
)


def digest(path):
    return sha256(path.read_bytes()).hexdigest()


def require(condition, why):
    if not condition:
        raise ValueError(why)


def detach(layer, texture, count):
    """Only clear the stale path and corresponding shader connection, preserving all nodes."""
    from pxr import Sdf

    materials = layer.GetPrimAtPath("/World/Looks").nameChildren
    require(len(materials) == count, "unexpected material count")
    for m in materials:
        require(m.typeName == "Material", "unexpected scope")
        for node, kind, output, channel in WIRES:
            file = layer.GetAttributeAtPath(f"{m.path}/{node}.inputs:file")
            wire = layer.GetAttributeAtPath(f"{m.path}/Principled_BSDF.inputs:{channel}")
            target = f"{m.path}/{node}.outputs:{output}"
            expected = f"./SubUSDs/textures/{texture}_{kind}_1001.png"
            require(file and file.default == Sdf.AssetPath(expected), "unexpected texture path")
            require(
                wire and list(wire.connectionPathList.GetAppliedItems()) == [Sdf.Path(target)],
                "unexpected shader connection",
            )
            wire.connectionPathList.ClearEdits()
            file.ClearDefaultValue()


def validate_package(path):
    from pxr import Usd, UsdUtils

    z = Usd.ZipFile.Open(str(path))
    require(z and z.GetFileNames() == ["object.usd"], "unexpected USDZ members")
    info = z.GetFileInfo("object.usd")
    require(
        info.dataOffset == 64 and not info.compressionMethod and not info.encrypted,
        "wrong USDZ alignment or compression",
    )
    with zipfile.ZipFile(path) as archive:
        require(
            archive.testzip() is None and archive.read("object.usd").startswith(b"PXR-USDC"),
            "invalid crate or CRC",
        )
    layers, assets, missing = UsdUtils.ComputeAllDependencies(str(path))
    require(len(layers) == 1 and not assets and not missing, "unexpected USDZ dependency")
    return layers[0]


def localize(layer):
    from pxr import Gf, Sdf

    looks = "/root/base_br/rsd455/RSD455/Looks"
    for name in MDL_FILES:
        if not name.endswith(".mdl"):
            continue
        attr = layer.GetAttributeAtPath(f"{looks}/{Path(name).stem}/Shader.info:mdl:sourceAsset")
        require(attr and attr.default == Sdf.AssetPath(BASE + name), "unexpected MDL")
        attr.default = Sdf.AssetPath("./Base/" + name)

    # The author-local Image_0.png is absent. Preserve the UV graph, scale,
    # bias and normal connections, making UsdUVTexture's fallback explicit.
    for parent in ("/root", "/root/base_br"):
        node = layer.GetPrimAtPath(f"{parent}/_materials/wrought_iron/图像纹理")
        attr = node.attributes["inputs:file"]
        require(attr.default.path.endswith("/Image_0.png"), "unexpected steel normal")
        attr.default = Sdf.AssetPath("")
        Sdf.AttributeSpec(node, "inputs:fallback", Sdf.ValueTypeNames.Float4).default = Gf.Vec4f(
            0, 0, 0, 1
        )


def pinned(path, expected):
    require(path.resolve() == path and path.is_file(), f"missing or indirect input {path}")
    data = path.read_bytes()
    require(sha256(data).hexdigest() == expected, f"wrong original {path}")
    return data


def convert(src, dest, key):
    from pxr import Sdf, Usd

    # Open only a private copy of the verified bytes. Edit an anonymous layer.
    with TemporaryDirectory() as tmp:
        work = Path(tmp)
        source = work / src.name
        source.write_bytes(pinned(src, SOURCES[key][0] if key else ORIGINAL))
        layer = Sdf.Layer.CreateAnonymous("memory.usda")
        layer.TransferContent(Sdf.Layer.FindOrOpen(str(source)))
        if key:
            detach(layer, *SOURCES[key][1:])
        else:
            localize(layer)
        crate = work / "converted.usd"
        require(layer.Export(str(crate), args={"format": "usdc"}), "crate write failed")
        if key:
            os.utime(crate, (946684800, 946684800))
            with Usd.ZipFileWriter.CreateNew(str(dest)) as writer:
                writer.AddFile(str(crate), "object.usd")
            out = validate_package(dest)
        else:
            dest.write_bytes(crate.read_bytes())
            out = Sdf.Layer.FindOrOpen(str(dest))
        require(out.ExportToString() == layer.ExportToString(), "USD round-trip changed properties")


def layers():
    return {f"{GARMENTS}/{key}/object.usdz": key for key in SOURCES} | {f"{STAND}/object.usd": None}


def inventory(overlay):
    """Check the complete overlay before publishing or recovering a lost receipt."""
    expected = {
        Path(name): (SOURCES[key][0], DERIVED[key]) if key else (ORIGINAL, LOCAL)
        for name, key in layers().items()
    }
    for name, checksum in MDL_FILES.items():
        expected[Path(STAND) / "Base" / name] = (checksum, checksum)

    # Even an extra layout or JPEG would override an input verified in the original tree.
    directories = {p for path in expected for p in path.parents}
    require(overlay.resolve() == overlay and overlay.is_dir(), "invalid overlay directory")
    for directory in directories:
        folder = overlay / directory
        require(folder.resolve() == folder and folder.is_dir(), "missing or indirect directory")
        for item in folder.iterdir():
            rel = item.relative_to(overlay)
            allowed = rel in directories if item.is_dir() else rel in expected and item.is_file()
            require(not item.is_symlink() and allowed, "unexpected overlay entry " + str(rel))

    rows = []
    for rel, (source, checksum) in sorted(expected.items(), key=lambda x: str(x[0])):
        path = overlay / rel
        require(path.is_file() and digest(path) == checksum, "wrong derivative " + str(rel))
        rows.append(dict(path=str(rel), source=source, sha256=checksum, size=path.stat().st_size))
    return rows


def build(root, materials, destination):
    from pxr import Usd

    require(
        version("usd-core") == "25.5.1" and Usd.GetVersion() == (0, 25, 5), "use usd-core 25.5.1"
    )
    require(os.environ.get("TZ") == "UTC", "run this process under TZ=UTC")
    time.tzset()
    for folder in (root, materials):
        require(folder.resolve() == folder and folder.is_dir(), "invalid input root")
        require(not destination.is_relative_to(folder), "output overlaps input")
    require(
        destination.resolve() == destination and not destination.exists(), "expected fresh output"
    )
    with TemporaryDirectory(dir=destination.parent) as tmp:
        stage = Path(tmp) / "overlay"
        for rel, key in layers().items():
            path = stage / rel
            path.parent.mkdir(parents=True)
            convert(root / rel, path, key)
        for name, checksum in MDL_FILES.items():
            rel = f"{STAND}/Base/{name}"
            path = stage / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(pinned(materials / path.name, checksum))
        rows = inventory(stage)
        stage.rename(destination)
    return rows


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    create = commands.add_parser("build", help="create derivatives in a new directory")
    create.add_argument("root", type=Path, help="original tree containing Assets/")
    create.add_argument("materials", type=Path, help="flat isaac-materials directory")
    create.add_argument("output", type=Path, help="new overlay outside the originals")
    inspect = commands.add_parser("verify", help="check all derivatives and reissue the receipt")
    inspect.add_argument("output", type=Path, help="existing overlay")
    args = parser.parse_args()
    if args.command == "build":
        report = build(args.root, args.materials, args.output)
    else:
        report = inventory(args.output)
    print(json.dumps(report, indent=2))
