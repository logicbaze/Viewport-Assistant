"""Run inside Blender after installing the ZIP. Migrate Codex settings safely."""
import json
import sys

import addon_utils
import bpy

old = sys.modules.get('codex_blender')
if old and old._state.get('busy'):
    raise RuntimeError('The existing Codex task is still active. Finish or stop it before migrating.')
legacy = bpy.context.preferences.addons.get('codex_blender')
if not legacy:
    raise RuntimeError('Enable Codex for Blender 1.x before running its settings migration.')
if bpy.context.preferences.addons.get('blender_assistant'):
    raise RuntimeError('The current assistant is already enabled. Existing settings were preserved.')
configuration = {name: getattr(legacy.preferences, name) for name in ('executable', 'workspace', 'thread_id')}
values = {}
messages = []
if old:
    messages = [dict(message) for message in old._state['messages']]
    value = old.settings()
    values = {name: getattr(value, name) for name in
              ('prompt', 'include_scene', 'auto_apply', 'history_lines', 'show_usage')}

bpy.utils.refresh_script_paths()
try:
    addon_utils.disable('codex_blender', default_set=True)
    addon_utils.enable('blender_assistant', default_set=True, persistent=True)
    import blender_assistant as assistant
    preferences = bpy.context.preferences.addons['blender_assistant'].preferences
    if configuration.get('executable'):
        preferences.executable = configuration['executable']
    if configuration.get('workspace'):
        preferences.workspace = configuration['workspace']
    preferences.codex_thread_id = configuration.get('thread_id', '')
    for key, value in values.items():
        setattr(assistant.settings(), key, value)
    assistant._state['messages'] = messages
    assistant._histories['CODEX'] = messages
    for area in bpy.context.screen.areas:
        if area.type == 'VIEW_3D':
            area.spaces.active.show_region_ui = True
            area.tag_redraw()
    # Sidebar categories are rebuilt on the next UI redraw after registration.
    def show_assistant_panel():
        for window in bpy.context.window_manager.windows:
            for area in window.screen.areas:
                if area.type == 'VIEW_3D':
                    for region in area.regions:
                        if region.type == 'UI':
                            try:
                                region.active_panel_category = 'Assistant'
                            except TypeError:
                                pass
                    area.tag_redraw()
    bpy.app.timers.register(show_assistant_panel, first_interval=.5)
    bpy.ops.wm.save_userpref()
    print(json.dumps(dict(enabled=addon_utils.check('blender_assistant'),
                          migrated_messages=len(messages), retained_codex_conversation=bool(preferences.codex_thread_id))))
except Exception:
    if 'blender_assistant' in bpy.context.preferences.addons:
        addon_utils.disable('blender_assistant', default_set=True)
    restored_module = addon_utils.enable('codex_blender', default_set=True, persistent=True)
    restored = bpy.context.preferences.addons['codex_blender'].preferences
    for key, value in configuration.items():
        setattr(restored, key, value)
    for key, value in values.items():
        setattr(restored_module.settings(), key, value)
    restored_module._state['messages'] = messages
    bpy.ops.wm.save_userpref()
    raise
