"""Install a release ZIP in a disposable Blender profile, enable it, then disable it."""

import argparse
import os
from pathlib import Path
import subprocess
import tempfile


CHECK = """
import sys
from pathlib import Path
import bpy

archive, profile = map(Path, sys.argv[-2:])
scripts = Path(bpy.utils.user_resource('SCRIPTS')).resolve()
assert scripts == profile / 'scripts', scripts
assert bpy.ops.preferences.addon_install(filepath=str(archive)) == {'FINISHED'}
assert bpy.ops.preferences.addon_enable(module='blender_assistant') == {'FINISHED'}
import blender_assistant as addon

installed = scripts / 'addons' / 'blender_assistant'
assert Path(addon.__file__).resolve().parent == installed
assert addon.bl_info['name'] == 'Viewport Assistant'
assert addon.BLENDERASSISTANT_PT_Panel.bl_category == 'Assistant'
assert addon.prefs() is not None and not addon.settings().auto_apply
assert (installed / 'claude_worker.py').is_file() and (installed / 'LICENSE').is_file()
assert bpy.ops.preferences.addon_disable(module='blender_assistant') == {'FINISHED'}
assert not hasattr(bpy.types.WindowManager, 'blender_assistant')
print('PASS: installed, enabled and disabled the packaged add-on in a fresh Blender profile')
"""


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    parser.add_argument("--blender", default="blender", help="Blender executable on PATH or its absolute path")
    args = parser.parse_args()
    archive = args.archive.resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="viewport-assistant-") as temp:
        profile = Path(temp).resolve()
        env = os.environ.copy()
        env["BLENDER_USER_RESOURCES"] = str(profile)
        for name in ("scripts", "config", "extensions"):
            directory = profile / name
            directory.mkdir()
            env["BLENDER_USER_" + name.upper()] = str(directory)
        subprocess.run([
            args.blender, "--background", "--factory-startup", "--disable-autoexec",
            "--python-exit-code", "1", "--python-expr", CHECK, "--", str(archive), str(profile),
        ], cwd=profile, env=env, check=True)
