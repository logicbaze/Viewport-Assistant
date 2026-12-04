"""Factory Blender only; no Codex inference or account access."""
from pathlib import Path
import sys
import time
from types import SimpleNamespace

import bpy

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import blender_assistant as addon

addon.register()
assert addon.bl_info['name'] == 'Viewport Assistant'

class Client:
    def __init__(self):
        self.replies = []
        self.requests = []
    def respond(self, rid, result):
        self.replies.append((rid, result))
    def close(self):
        pass
    def request(self, method, params, callback):
        self.requests.append((method, params, callback))
        return len(self.requests)

client = Client()
addon._client = client
addon._state.update(thread='fixture', ready=True, scene=bpy.context.scene)
cube = bpy.data.objects['Cube']
request = dict(id=99, method='item/tool/call', params=dict(
    threadId='fixture', turnId='turn', tool='blender_python',
    arguments=dict(summary='Move the cube', code='bpy.data.objects["Cube"].location.x = 4')))
addon.handle_event(request)
assert cube.location.x == 0, 'Code must wait for review by default'
assert addon._state['action']
bpy.ops.blender_assistant.control(action='decline')
assert cube.location.x == 0 and not client.replies[-1][1]['success']
addon.handle_event(request)
assert bpy.ops.blender_assistant.apply_action() == {'FINISHED'}
assert cube.location.x == 4 and client.replies[-1][1]['success']

# A queued action cannot cross into a different scene.
addon.handle_event(request)
other = bpy.data.scenes.new('Other')
bpy.context.window.scene = other
bpy.ops.blender_assistant.apply_action()
assert not client.replies[-1][1]['success']
assert 'active scene changed' in client.replies[-1][1]['contentItems'][0]['text']
bpy.context.window.scene = bpy.data.scenes['Scene']

# Follow-ups steer the same turn and release its old proposed action without
# waiting for an ack, avoiding a pending-tool/steer deadlock.
addon._state.update(busy=True, turn='active-turn', ready=True)
addon.handle_event(request)
addon.settings().prompt = 'Actually move it to X=7, not X=4.\nKeep the other axes.'
assert bpy.ops.blender_assistant.send() == {'FINISHED'}
method, params, accepted = client.requests[-1]
assert method == 'turn/steer' and params['expectedTurnId'] == 'active-turn'
assert 'model' not in params and addon._state['action'] is None
assert not client.replies[-1][1]['success']
assert addon.BLENDERASSISTANT_OT_Send.poll(bpy.context), 'Further adjustments must remain available'
assert bpy.ops.blender_assistant.apply_action() == {'CANCELLED'}
accepted({'turnId':'active-turn'}, None)
assert addon._state['action'] is None
assert addon._state['review_after_steer'] and not addon._state['steer_pending']
assert cube.location.x == 4, 'The superseded action must not execute'

addon.settings().prompt = 'Another adjustment'
bpy.ops.blender_assistant.send()
failed = client.requests[-1][2]
addon.settings().prompt = 'Draft typed while the adjustment is in flight'
failed(None, {'message':'No active turn'})
assert addon.settings().prompt == 'Draft typed while the adjustment is in flight'
assert addon._state['ready'] and 'not delivered' in addon._state['notice']
assert not addon._state['steer_pending']

# A sparse quota event must retain other metering buckets.
addon._state['quota'] = dict(rateLimitsByLimitId={
    'codex':dict(primary=dict(usedPercent=10)), 'second':dict(primary=dict(usedPercent=25))})
addon.handle_event(dict(method='account/rateLimits/updated', params=dict(
    rateLimits=dict(limitId='codex', primary=dict(usedPercent=20)))))
rows = addon.protocol.quota_windows(addon._state['quota'])
assert {row['bucket']:row['remaining'] for row in rows} == {'codex':80, 'second':75}

# Catch unsupported native UI methods with a quota-bearing panel, not just
# registration. Blender 5.2.1 does not expose UILayout.progress.
class NativeLayoutProbe:
    def __getattr__(self, name):
        if name not in bpy.types.UILayout.bl_rna.functions:
            raise AttributeError(name)
        return lambda *args, **kwargs: self
class PanelProbe:
    layout = NativeLayoutProbe()
addon.BLENDERASSISTANT_PT_Panel.draw(PanelProbe(), bpy.context)

# The status line separates running work, waiting on the user, and idle.
addon._state.update(busy=True, turn='active-turn', phase='Working', action=None,
                    turn_started=time.time()-65, activity='Thinking')
text, icon, alert = addon.status()
assert text.startswith('Thinking') and '1:05' in text and not alert, text

# Questions: a single-choice option answers at once.
ask = dict(id=120, method='item/tool/call', params=dict(
    threadId='fixture', turnId='active-turn', tool='blender_ask_user', arguments=dict(
        question='Which look?', options=[dict(label='Warm', description='Golden key light'),
                                         dict(label='Cool')])))
addon.handle_event(ask)
text, icon, alert = addon.status()
assert alert and 'answer' in text and icon == 'QUESTION'
addon.BLENDERASSISTANT_PT_Panel.draw(PanelProbe(), bpy.context)
assert addon.BLENDERASSISTANT_OT_Answer.description(bpy.context, SimpleNamespace(index=0)) == 'Golden key light'
assert bpy.ops.blender_assistant.answer(index=1) == {'FINISHED'}
assert client.replies[-1] == (120, addon.protocol.tool_result('User selected: Cool'))
assert addon._state['question'] is None and addon._state['messages'][-1]['role'] == 'You (answer)'

# "Other": typed text answers the question instead of steering the turn.
addon.handle_event(dict(ask, id=121))
sent = len(client.requests)
addon.settings().prompt = 'Something in between'
assert bpy.ops.blender_assistant.send() == {'FINISHED'}
assert len(client.requests) == sent, 'An answer must not be sent as turn/steer'
assert client.replies[-1][0] == 121
assert client.replies[-1][1]['contentItems'][0]['text'] == 'User answered in their own words: Something in between'
assert addon.settings().prompt == ''

# Multi-select toggles, then sends every picked option.
multi = dict(ask, id=122, params=dict(ask['params'], arguments=dict(
    question='Which passes?', multiSelect=True,
    options=[dict(label='Beauty'), dict(label='Depth'), dict(label='Mist')])))
addon.handle_event(multi)
assert bpy.ops.blender_assistant.answer(index=-1) == {'CANCELLED'}, 'Nothing picked yet'
for index in (0, 1, 2, 1):
    bpy.ops.blender_assistant.answer(index=index)
addon.BLENDERASSISTANT_PT_Panel.draw(PanelProbe(), bpy.context)
assert bpy.ops.blender_assistant.answer(index=-1) == {'FINISHED'}
assert client.replies[-1] == (122, addon.protocol.tool_result('User selected: Beauty, Mist'))

# Invalid questions fail the tool call; a finished turn drops a pending question.
addon.handle_event(dict(ask, id=123, params=dict(ask['params'], arguments=dict(options=[]))))
assert not client.replies[-1][1]['success'] and addon._state['question'] is None
addon.handle_event(dict(ask, id=124))
addon.handle_event(dict(method='turn/completed', params=dict(turn=dict(id='active-turn', status='completed'))))
assert addon._state['question'] is None
text, icon, alert = addon.status()
assert text.startswith('Idle') and 'finished' in text and not alert, text

# Every icon the panel can show exists in this Blender.
icons = set(bpy.types.UILayout.bl_rna.functions['label'].parameters['icon'].enum_items.keys())
used = {'ERROR', 'UNLINKED', 'QUESTION', 'INFO', 'CANCEL', 'SORTTIME', 'FILE_REFRESH', 'CHECKMARK',
        'CHECKBOX_HLT', 'CHECKBOX_DEHLT', 'RIGHTARROW', 'GREASEPENCIL', 'FILE_FOLDER', 'X', 'FILE',
        *addon.FILE_ICONS.values(), 'FILE_BLEND'}
assert used <= icons, used - icons

# Provider switching is blocked during work and keeps separate histories/IDs.
addon._state.update(busy=True, turn='active-turn')
addon.settings().provider = 'CLAUDE'
assert addon.settings().provider == 'CODEX', 'An active task must not be disconnected by provider selection'
addon._state.update(busy=False, turn='')
addon.settings().provider = 'CLAUDE'
assert addon._client is None and addon._state['provider'] == 'CLAUDE'
configuration = SimpleNamespace(codex_thread_id='codex-thread', claude_thread_id='claude-thread')
assert addon.saved_thread(configuration) == 'claude-thread'
addon.store_thread(configuration, 'new-claude-thread')
assert configuration.codex_thread_id == 'codex-thread'
addon.settings().provider = 'CODEX'
assert addon.saved_thread(configuration) == 'codex-thread'

# Claude attachments: any file can be attached; prompts pick up @mentions and
# dropped paths (quoted or with backslash-escaped spaces) as Claude Code does.
import os, tempfile
folder = Path(tempfile.mkdtemp()).resolve()
image, audio, notes = folder/'ref frame.png', folder/'voice over (v3).mp3', folder/'notes.md'
for path in (image, audio, notes):
    path.write_bytes(b'x')
addon.prefs = lambda: SimpleNamespace(workspace=str(folder))
escaped = str(audio).replace(' ', '\\ ').replace('(', '\\(').replace(')', '\\)')
found = addon.prompt_files(f'Sync to {escaped}, match @"{image}" and read @notes.md. '
                           f'Mail me@example.com about /no/such/file or {folder}.', addon.workspace())
assert found == [str(audio), str(image), str(notes)], found
assert addon.prompt_files('see ~/no-such-file-here and/or this', folder) == []

addon.settings().provider = 'CLAUDE'
addon._client = client
addon._state.update(thread='fixture', ready=True, busy=False, turn='', scene=bpy.context.scene, question=None)
assert bpy.ops.blender_assistant.attach('EXEC_DEFAULT', directory=str(folder),
    files=[dict(name=image.name), dict(name=audio.name), dict(name=image.name)]) == {'FINISHED'}
assert addon._state['attachments'] == [str(image), str(audio)]
addon.BLENDERASSISTANT_PT_Panel.draw(PanelProbe(), bpy.context)
assert bpy.ops.blender_assistant.detach(index=0) == {'FINISHED'}
assert addon._state['attachments'] == [str(audio)]
addon.settings().prompt = f'Use @{notes.name} for the cut timing'
addon.settings().include_scene = False
assert bpy.ops.blender_assistant.send() == {'FINISHED'}
method, params, started = client.requests[-1]
assert method == 'turn/start'
assert [item['path'] for item in params['input'] if item['type'] == 'localFile'] == [str(audio), str(notes)]
assert addon._state['attachments'] == [] and addon._state['messages'][-1]['text'].endswith(
    '[Attached: voice over (v3).mp3, notes.md]')
started(None, {'message': 'fixture failure'})
assert addon._state['attachments'] == [str(audio), str(notes)], 'A failed send keeps its attachments'
addon._state.update(phase='Ready', ready=True, busy=False, turn='')
addon.settings().prompt = ''
assert bpy.ops.blender_assistant.send() == {'FINISHED'}, 'Files can be sent without text'
assert [item['type'] for item in client.requests[-1][1]['input']] == ['localFile', 'localFile']
assert addon.file_icon(str(audio)) == 'FILE_SOUND' and addon.file_icon('/x/a.blend') == 'FILE_BLEND'
addon._state.update(busy=False, turn='', attachments=[])
addon.settings().provider = 'CODEX'
addon.fail('Fixture initialization error')
assert not addon.BLENDERASSISTANT_OT_Send.poll(bpy.context)
addon.disconnect()
assert addon._state['thread'] == '' and not addon._state['ready']
addon.unregister()
assert not hasattr(bpy.types.WindowManager, 'blender_assistant')
print('PASS: review/decline/apply, scene-change guard, quota bucket merge, status line, questions, attachments, stale-thread prevention, cleanup')
