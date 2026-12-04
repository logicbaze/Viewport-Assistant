"""Reload the installed assistant while retaining provider conversations and drafts."""
import copy
import importlib
import json

import addon_utils
import bpy
import blender_assistant as assistant

if assistant._state['busy']:
    raise RuntimeError('Finish or stop the assistant task before updating the add-on.')
value = assistant.settings()
saved_settings = {key: getattr(value, key) for key in
    ('provider', 'prompt', 'include_scene', 'auto_apply', 'history_lines', 'show_usage')}
draft_files = [dict(path=item.filepath, kind=item.kind) for item in getattr(value, 'attachments', [])]
claude_files = list(assistant._state.get('attachments', []))
histories = copy.deepcopy(assistant._histories)
histories[assistant._state['provider']] = copy.deepcopy(assistant._state['messages'])
records = copy.deepcopy(getattr(assistant, '_file_records', {}))
preferences = assistant.prefs()
saved_preferences = {key: getattr(preferences, key) for key in
    ('executable', 'workspace', 'claude_executable', 'claude_python',
     'codex_thread_id', 'claude_thread_id')}
addon_utils.disable('blender_assistant', default_set=False)
importlib.invalidate_caches()
importlib.reload(assistant.protocol)
importlib.reload(assistant)
addon_utils.enable('blender_assistant', default_set=True, persistent=True)
assert addon_utils.check('blender_assistant')[1]
for key, value in saved_preferences.items():
    setattr(assistant.prefs(), key, value)
for key, value in saved_settings.items():
    setattr(assistant.settings(), key, value)
assistant._histories.update(histories)
assistant._state['messages'] = histories[saved_settings['provider']]
assistant._state['attachments'] = claude_files
assistant._file_records.update(records)
for entry in draft_files:
    item = assistant.settings().attachments.add()
    item.filepath, item.kind = entry['path'], entry['kind']
bpy.ops.wm.save_userpref()
assistant.redraw()
print(json.dumps({'version': assistant.bl_info['version'],
                  'preserved_messages': {key: len(value) for key, value in histories.items()},
                  'provider': assistant._state['provider']}))
