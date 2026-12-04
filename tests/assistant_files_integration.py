"""Small live Codex visual/text/binary attachment check in factory Blender."""
from pathlib import Path
from types import SimpleNamespace
import shutil
import sys
import tempfile
import time

import bpy

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import blender_assistant as addon

addon.register()
configuration = SimpleNamespace(executable=shutil.which('codex'), workspace=str(ROOT),
    codex_thread_id='', claude_thread_id='', claude_executable=shutil.which('claude'),
    claude_python=str(ROOT / '.venv-assistant' / ('Scripts/python.exe' if sys.platform == 'win32' else 'bin/python')))
addon.prefs = lambda: configuration
original_rpc = addon.rpc
def rpc(method, params=None, callback=None):
    if method == 'turn/start':
        params = dict(params, effort='low')
    return original_rpc(method, params, callback)
addon.rpc = rpc

def wait_until(predicate, timeout=180):
    deadline = time.monotonic()+timeout
    while not predicate() and time.monotonic() < deadline:
        addon.pump()
        if addon._state['phase'] in {'Error', 'Failed'}:
            raise RuntimeError(addon._state['notice'])
        if addon._state['action'] or addon._state['question']:
            raise RuntimeError('This read-only test must not require a scene action or question')
        time.sleep(.05)
    assert predicate(), addon._state['notice']

try:
    with tempfile.TemporaryDirectory(prefix='assistant live files ') as folder:
        folder = Path(folder).resolve()
        note = folder/'note.txt'
        note.write_text('The unique text marker is TEXT_AMBER_42.')
        binary = folder/'asset.custom'
        binary.write_bytes(b'\x00BINARY_JADE_73\x00\xff')
        image = bpy.data.images.new('Input Fixture', width=32, height=32)
        image.pixels[:] = [0, 0, 1, 1]*1024
        image.filepath_raw = str(folder/'reference.png')
        image.file_format = 'PNG'
        image.save()
        assert bpy.ops.blender_assistant.connect() == {'FINISHED'}
        wait_until(lambda: addon._state['ready'])
        addon.settings().include_scene = False
        bpy.ops.blender_assistant.codex_attach(directory=str(folder), files=[
            dict(name=name) for name in ('reference.png', 'note.txt', 'asset.custom')])
        addon.settings().prompt = (
            'Read-only file input integration test. Identify the dominant color of the attached image, '
            'repeat the unique marker from note.txt, and use blender_read_attachment in hex format to '
            'inspect asset.custom and recover its readable ASCII marker. Reply in one sentence with '
            'the color and both markers. Use only the attachment read tool. Do not change the scene, '
            'do not run blender_python, do not ask questions, and do not use external tools.')
        cube = bpy.data.objects['Cube']
        transform = cube.matrix_world.copy()
        assert bpy.ops.blender_assistant.send() == {'FINISHED'}
        wait_until(lambda: not addon._state['busy'])
        reply = '\n'.join(m['text'] for m in addon._state['messages'] if m['role']=='Codex')
        assert 'blue' in reply.lower(), reply
        assert 'TEXT_AMBER_42' in reply and 'BINARY_JADE_73' in reply, reply
        assert cube.matrix_world == transform
        assert not addon.settings().attachments
        print('MODEL', addon._state['model'], flush=True)
        print('REPLY', reply, flush=True)
        print('PASS: actual Codex visual image, text content and binary-file read; no scene modifications', flush=True)
finally:
    addon.unregister()
