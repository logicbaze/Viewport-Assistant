"""Build the installable Viewport Assistant ZIP using only the Python standard library."""

import ast
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


ROOT = Path(__file__).resolve().parent
PACKAGE = ROOT / "blender_assistant"


def addon_version():
    # Blender owns the metadata. Reading the literal avoids importing bpy in a shell.
    for node in ast.parse((PACKAGE / "__init__.py").read_text(encoding="utf-8")).body:
        if isinstance(node, ast.Assign) and any(
            isinstance(target, ast.Name) and target.id == "bl_info" for target in node.targets
        ):
            version = ast.literal_eval(node.value)["version"]
            return ".".join(map(str, version))
    raise ValueError("Missing bl_info in the add-on")


def build():
    dist = ROOT / "dist"
    dist.mkdir(exist_ok=True)
    target = dist / f"viewport-assistant-{addon_version()}.zip"
    files = [*PACKAGE.glob("*.py"), PACKAGE / "README.md", ROOT / "LICENSE"]
    with TemporaryDirectory(dir=dist) as staging:
        archive = Path(staging) / target.name
        with ZipFile(archive, "w") as bundle:
            for path in sorted(files, key=lambda file: file.name):
                # Leave checkout timestamps and host file modes out of the archive.
                info = ZipInfo(f"{PACKAGE.name}/{path.name}")
                info.create_system = 3
                info.external_attr = 0o100644 << 16
                bundle.writestr(info, path.read_bytes(), compress_type=ZIP_DEFLATED)
        archive.replace(target)
    return target


if __name__ == "__main__":
    print(build())
