"""Live provider test in factory Blender; never edits the user's open scene."""
from pathlib import Path
from types import SimpleNamespace
import sys
import time
import shutil

import bpy

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import blender_assistant as addon

addon.register()
configuration = SimpleNamespace(executable=shutil.which('codex'), workspace=str(ROOT), codex_thread_id='', claude_thread_id='', claude_executable=shutil.which('claude'),
                                claude_python=str(ROOT / '.venv-assistant' / ('Scripts/python.exe' if sys.platform == 'win32' else 'bin/python')))
addon.prefs = lambda: configuration
if '--claude' in sys.argv:
    addon.settings().provider = 'CLAUDE'
real_rpc = addon.rpc
def low_effort(method, params=None, callback=None):
    if method == 'turn/start':
        params = dict(params, effort='low')
    return real_rpc(method, params, callback)
addon.rpc = low_effort

def wait_until(predicate, timeout=120):
    deadline = time.monotonic()+timeout
    while not predicate() and time.monotonic() < deadline:
        addon.pump()
        if addon._state['phase'] == 'Error':
            raise RuntimeError(addon._state['notice'])
        if addon._state['phase'] in {'Completed', 'Failed', 'Interrupted'} and not predicate():
            raise RuntimeError('Turn ended before expected result: '+addon.transcript())
        time.sleep(.05)
    assert predicate(), ('Timeout', addon._state['phase'], addon._state['notice'])

try:
    assert bpy.ops.blender_assistant.connect() == {'FINISHED'}
    wait_until(lambda: addon._state['ready'])
    assert addon._state['model'] and addon._state['account_type']
    wait_until(lambda: bool(addon._state['quota']))
    print('CONNECTED', addon._state['model'], addon._state['plan'], flush=True)
    addon.settings().prompt = (
        'Integration test in an isolated factory Blender scene: use blender_scene to inspect, '
        'then blender_python to set the custom property codex_bridge_smoke="ok" on the existing Cube. '
        'Do not create objects, change transforms, use other tools, or write any files. '
        'After the tool succeeds, reply briefly with the Cube name and property value.')
    cube = bpy.data.objects['Cube']
    transform = cube.matrix_world.copy()
    assert bpy.ops.blender_assistant.send() == {'FINISHED'}
    wait_until(lambda: addon._state['action'] is not None, timeout=180)
    assert cube.get('codex_bridge_smoke') is None, 'Actions must wait for review'
    assert addon._state['phase'] == 'Review scene action'
    print('REVIEW', addon._state['action']['summary'], flush=True)
    expected_value = 'ok'
    if '--steer' in sys.argv:
        original_action = addon._state['action']['id']
        original_turn = addon._state['turn']
        addon.settings().prompt = (
            'Adjustment to the running task: set codex_bridge_smoke to "adjusted" instead of "ok".\n'
            'Keep the same Cube and do not change anything else. Propose the revised Python action.')
        assert bpy.ops.blender_assistant.send() == {'FINISHED'}
        wait_until(lambda: addon._state['action'] is not None
                   and addon._state['action']['id'] != original_action, timeout=180)
        assert addon._state['turn'] == original_turn
        assert cube.get('codex_bridge_smoke') is None, 'The obsolete action must not run'
        expected_value = 'adjusted'
        print('STEERED SAME TURN', addon._state['action']['summary'], flush=True)
    assert bpy.ops.blender_assistant.apply_action() == {'FINISHED'}
    wait_until(lambda: not addon._state['busy'], timeout=180)
    assert cube.get('codex_bridge_smoke') == expected_value
    assert cube.matrix_world == transform
    assert addon._state['usage']['total']['totalTokens'] > 0
    assert any(m['role'] == addon.provider_name() and expected_value in m['text'] for m in addon._state['messages'])
    print('USAGE', addon._state['usage'], flush=True)
    print('REPLY', addon.transcript(), flush=True)
    print('PASS:', addon.provider_name(), 'live chat, reviewed scene edit, token usage, steering' if '--steer' in sys.argv else 'live chat, reviewed scene edit, token usage', flush=True)
    if '--lifecycle' in sys.argv:
        previous_thread = addon._state['thread']
        addon.disconnect()
        assert bpy.ops.blender_assistant.connect() == {'FINISHED'}
        wait_until(lambda: addon._state['ready'])
        assert addon._state['thread'] == previous_thread, 'Reconnect must resume the same conversation'
        addon.settings().prompt = (
            'Resume test: propose changing that same Cube custom property to "should-not-run". '
            'Use blender_python only. This action will be interrupted before approval.')
        assert bpy.ops.blender_assistant.send() == {'FINISHED'}
        wait_until(lambda: addon._state['action'] is not None, timeout=180)
        assert 'codex_bridge_smoke' in addon._state['action']['code'], 'Resumed context must remember the property'
        assert bpy.ops.blender_assistant.control(action='stop') == {'FINISHED'}
        wait_until(lambda: not addon._state['busy'])
        assert addon._state['phase'] == 'Interrupted'
        assert addon._state['action'] is None
        assert cube.get('codex_bridge_smoke') == expected_value
        print('PASS: reconnect preserves conversation; stop cancels pending scene edit', flush=True)
finally:
    addon.unregister()
